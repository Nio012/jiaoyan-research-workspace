"""Unified Dual-Thermometer Data Engine:
1. Broad Macro & Policy Liquidity Thermometer (PBOC OMO Net Injection, CN/US 10Y Yields, VIX, DXY, USDCNY, Policy News)
2. A-Share Market Sentiment & Leverage Thermometer (Tonghuashun fuyao Turnover/Limit-Up/Ladder/Hot Stocks + Eastmoney Margin Financing + Rolling Percentile)
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
import yaml

from advisor.connectors.research_mcp import MCPError, ResearchMCP, discover
from advisor.web.data_freshness import (
    SHANGHAI,
    a_share_market_phase,
    can_reuse_tier1_a_share,
    can_reuse_tier2_daily_release,
    can_reuse_tier3_overseas,
    expected_tier2_date,
    is_stale_reuse_reason,
    normalize_refresh_mode,
    shanghai_now,
    validate_fresh_tier2_date,
)

CORE_INDICES: tuple[tuple[str, str, str], ...] = (
    ("000001.SH", "上证指数", "大盘"),
    ("399001.SZ", "深证成指", "大盘"),
    ("000300.SH", "沪深300", "核心宽基"),
    ("399006.SZ", "创业板指", "成长进攻"),
    ("000688.SH", "科创50", "硬科技"),
    ("000852.SH", "中证1000", "小盘弹性"),
    ("000015.SH", "上证红利", "红利防御"),
)

POLICY_KEYWORDS = (
    "央行", "人民银行", "逆回购", "MLF", "降准", "降息", "LPR", "公开市场",
    "证监会", "发改委", "财政部", "国务院", "政治局", "国常会", "金融监管",
    "美联储", "鲍威尔", "美债", "CPI", "PPI", "社融", "PMI", "关税", "汇率",
)

_CACHE_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_MACRO_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_MACRO_FORCE_COOLDOWN_SECONDS = 15.0
_NEWS_DEBOUNCE_SECONDS = 30.0
THERMOMETER_VERSION = "2.2"

_DEFAULT_THRESHOLDS: dict[str, Any] = {
    "version": "2.2.0",
    "freshness_multipliers": {"fresh": 1.0, "stale": 0.5, "cached_fallback": 0.5},
    "broad_macro": {
        "degraded_coverage_threshold": 0.50,
        "weights": {"pboc_omo": 0.25, "cn10y": 0.20, "us10y": 0.20, "vix": 0.20, "usdcny": 0.15},
        "regimes": {"loose_min": 68.0, "neutral_min": 52.0, "tight_min": 38.0},
        "omo_validation": {"min_rate_pct": 0.5, "max_rate_pct": 5.0, "max_abs_yi": 50000.0},
    },
    "market_sentiment": {
        "degraded_coverage_threshold": 0.50,
        "weights": {"turnover": 0.25, "limit_ratio": 0.25, "seal_rate": 0.20, "max_ladder": 0.15, "margin_net_buy": 0.15},
        "regimes": {"ice_max": 25.0, "cold_max": 45.0, "warm_max": 68.0, "hot_max": 82.0},
    },
}


def load_thermometer_thresholds(project_root: Path | None = None) -> dict[str, Any]:
    root = Path(project_root) if project_root else Path(__file__).resolve().parents[3]
    cfg_path = root / "config" / "thermometer_thresholds.yaml"
    if cfg_path.is_file():
        try:
            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged = copy.deepcopy(_DEFAULT_THRESHOLDS)
                for k, v in loaded.items():
                    if isinstance(v, dict) and isinstance(merged.get(k), dict):
                        merged[k].update(v)
                    else:
                        merged[k] = v
                return merged
        except Exception:
            pass
    return copy.deepcopy(_DEFAULT_THRESHOLDS)


def _to_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _http_get_text(url: str, *, params: dict[str, Any] | None = None, timeout: float = 6.0, retries: int = 2, bypass_proxy: bool = True) -> str | None:
    full_url = url
    if params:
        sep = "&" if "?" in url else "?"
        full_url = f"{url}{sep}{urllib.parse.urlencode(params)}"

    curl_bin = shutil.which("curl")
    for attempt in range(retries):
        if curl_bin:
            cmd = [
                curl_bin, "-fsS", "--max-time", str(int(max(3, timeout))),
                "-A", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            ]
            if bypass_proxy:
                cmd.extend(["--noproxy", "*"])
            cmd.append(full_url)
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2, check=False)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout
            except Exception:
                pass
        try:
            sess = requests.Session()
            if bypass_proxy:
                sess.trust_env = False
            resp = sess.get(
                full_url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
                timeout=timeout,
            )
            if resp.status_code == 200 and resp.text.strip():
                return resp.text
        except Exception:
            pass
        if attempt + 1 < retries:
            time.sleep(0.35 * (attempt + 1))
    return None


def _http_get_json(url: str, *, params: dict[str, Any] | None = None, timeout: float = 6.0, retries: int = 2, bypass_proxy: bool = True) -> Any:
    text = _http_get_text(url, params=params, timeout=timeout, retries=retries, bypass_proxy=bypass_proxy)
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _percentile_score(current: float, history_values: list[float], *, higher_is_warmer: bool = True) -> tuple[float | None, int]:
    clean = [float(v) for v in history_values if isinstance(v, (int, float))]
    if len(clean) < 10:
        return None, len(clean)
    if higher_is_warmer:
        rank = sum(1 for v in clean if v <= current)
    else:
        rank = sum(1 for v in clean if v >= current)
    return round(rank / len(clean) * 100.0, 1), len(clean)


def _fetch_bond_yields() -> dict[str, Any]:
    data = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPTA_WEB_TREASURYYIELD",
            "columns": "SOLAR_DATE,EMM00166466,EMM00166462,EMG00001310",
            "pageSize": 5,
            "sortColumns": "SOLAR_DATE",
            "sortTypes": "-1",
        },
        timeout=6.0,
        retries=2,
        bypass_proxy=True,
    )
    rows = ((data or {}).get("result") or {}).get("data") or []
    if not rows:
        return {}
    latest = rows[0]
    cn10y = _to_float(latest.get("EMM00166466"))
    cn2y = _to_float(latest.get("EMM00166462"))
    us10y = _to_float(latest.get("EMG00001310"))
    spread_bp = round((cn10y - us10y) * 100, 1) if (cn10y is not None and us10y is not None) else None
    return {
        "date": str(latest.get("SOLAR_DATE") or "")[:10],
        "cn10y": round(cn10y, 4) if cn10y is not None else None,
        "cn2y": round(cn2y, 4) if cn2y is not None else None,
        "us10y": round(us10y, 4) if us10y is not None else None,
        "cn_us_spread_bp": spread_bp,
        "source": "东方财富中美国债收益率",
    }


def _fetch_global_market_anchors() -> dict[str, Any]:
    """Fetch VIX, DXY, USDCNY (and US10Y fallback) via Yahoo Finance chart API."""
    out: dict[str, Any] = {}
    targets = (
        ("vix", "%5EVIX", "VIX 恐慌指数"),
        ("dxy", "DX-Y.NYB", "美元指数 DXY"),
        ("usdcny", "CNY%3DX", "美元兑人民币"),
        ("us10y_yf", "%5ETNX", "美国 10Y 美债"),
    )
    for key, sym, label in targets:
        # Try direct first, then default proxy environment if needed
        payload = _http_get_json(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
            params={"range": "10d", "interval": "1d"},
            timeout=5.0,
            retries=2,
            bypass_proxy=False,
        )
        if not payload:
            payload = _http_get_json(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                params={"range": "10d", "interval": "1d"},
                timeout=5.0,
                retries=1,
                bypass_proxy=True,
            )
        try:
            res = ((payload or {}).get("chart") or {}).get("result") or []
            if not res:
                continue
            closes = [c for c in (((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []) if c is not None]
            if not closes:
                continue
            last_v = float(closes[-1])
            prev_v = float(closes[-2]) if len(closes) > 1 else None
            chg = round(last_v - prev_v, 3) if prev_v is not None else None
            out[key] = {"label": label, "value": round(last_v, 3), "change": chg, "source": "Yahoo Finance"}
        except Exception:
            continue
    return out


def _fetch_margin_rzrq() -> dict[str, Any]:
    data = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPTA_RZRQ_LSHJ",
            "columns": "DIM_DATE,RZYE,RQYE,RZRQYE,RZJME",
            "pageSize": 5,
            "sortColumns": "DIM_DATE",
            "sortTypes": "-1",
        },
        timeout=6.0,
        retries=2,
        bypass_proxy=True,
    )
    rows = ((data or {}).get("result") or {}).get("data") or []
    if not rows:
        return {}
    r0 = rows[0]
    rzrq_raw = _to_float(r0.get("RZRQYE"))
    rzjme_raw = _to_float(r0.get("RZJME"))
    return {
        "date": str(r0.get("DIM_DATE") or "")[:10],
        "total_balance_yi": round(rzrq_raw / 1e8, 2) if rzrq_raw is not None else None,
        "net_buy_yi": round(rzjme_raw / 1e8, 2) if rzjme_raw is not None else None,
        "source": "东方财富全市场两融",
    }


def _parse_pboc_omo_text(
    title: str,
    content: str,
    date_str: str,
    *,
    now: datetime | str | None = None,
    require_current_date: bool = False,
    min_rate_pct: float = 0.5,
    max_rate_pct: float = 5.0,
    max_abs_yi: float = 50000.0,
) -> dict[str, Any] | None:
    text = re.sub(r"<[^>]+>", "", f"{title} {content}")
    if "逆回购" not in text:
        return None
    parsed_date_str = str(date_str or "").strip()[:10]
    date_check = validate_fresh_tier2_date(parsed_date_str, "pboc_omo", now)
    if require_current_date and not date_check["fresh"]:
        return None

    # Extract injection (投放/开展...亿元), maturity (到期...亿元), net (净投放/净回笼...亿元)
    inj_m = re.search(r"(?:开展|进行)[^。；，]{0,20}?(\d+(?:\.\d+)?)\s*亿元[^。；，]{0,12}?逆回购", text)
    mat_m = re.search(r"(\d+(?:\.\d+)?)\s*亿元[^。；，]{0,12}?逆回购到期", text)
    net_m = re.search(r"净(投放|回笼)\s*(\d+(?:\.\d+)?)\s*亿元", text)
    rate_m = re.search(r"利率(?:为|维持在?|下调至?|上调至?)\s*(\d+(?:\.\d+)?)\s*%", text)

    inj = float(inj_m.group(1)) if inj_m else None
    mat = float(mat_m.group(1)) if mat_m else None
    net = None
    if net_m:
        val = float(net_m.group(2))
        net = val if net_m.group(1) == "投放" else -val
    elif inj is not None and mat is not None:
        net = round(inj - mat, 2)
    if net is None and inj is None:
        return None
    if inj is not None and net is not None and mat is None:
        mat = round(inj - net, 2)

    # Sanity-check extracted figures against plausible PBOC OMO ranges
    for v in (inj, mat, net):
        if v is not None and abs(v) > max_abs_yi:
            return None
    rate_val: float | None = None
    if rate_m:
        cand_rate = float(rate_m.group(1))
        if min_rate_pct <= cand_rate <= max_rate_pct:
            rate_val = cand_rate

    return {
        "date": parsed_date_str,
        "injection_yi": round(inj, 2) if inj is not None else None,
        "maturity_yi": round(mat, 2) if mat is not None else None,
        "net_injection_yi": round(net, 2) if net is not None else None,
        "rate_pct": rate_val,
        "auto_parsed": True,
        "stale": not date_check["fresh"],
        "stale_reason": "" if date_check["fresh"] else date_check["reason"],
        "headline": re.sub(r"<[^>]+>", "", title)[:90],
        "source": "央行公开市场逆回购（自动解析，供核验）",
    }


def _fetch_pboc_omo_auto(*, now: datetime | str | None = None) -> dict[str, Any] | None:
    raw = _http_get_text(
        "https://search-api-web.eastmoney.com/search/jsonp",
        params={
            "cb": "j",
            "param": json.dumps({
                "uid": "",
                "keyword": "央行 公开市场 逆回购 到期 净投放",
                "type": ["cmsArticleWebOld"],
                "client": "web",
                "clientType": "web",
                "clientVersion": "curr",
                "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "time", "pageIndex": 1, "pageSize": 8, "preTag": "", "postTag": ""}},
            }, ensure_ascii=False),
        },
        timeout=6.0,
        retries=2,
        bypass_proxy=True,
    )
    if not raw:
        return None
    try:
        j = json.loads(raw[raw.find("(") + 1 : raw.rfind(")")])
        arts = (j.get("result") or {}).get("cmsArticleWebOld") or []
        best_stale: dict[str, Any] | None = None
        for art in arts:
            parsed = _parse_pboc_omo_text(
                str(art.get("title") or ""),
                str(art.get("content") or ""),
                str(art.get("date") or ""),
                now=now,
                require_current_date=False,
            )
            if not parsed:
                continue
            if not parsed.get("stale"):
                return parsed
            if best_stale is None:
                best_stale = parsed
        return best_stale
    except Exception:
        return None


def _fetch_policy_news(project_root: Path | None = None) -> list[dict[str, Any]]:
    news: list[dict[str, Any]] = []
    # 1. Eastmoney 7x24 fast news
    data = _http_get_json(
        "https://np-listapi.eastmoney.com/comm/web/getFastNewsList",
        params={"client": "web", "biz": "web_724", "fastColumn": "102", "sortEnd": "", "pageSize": 35, "req_trace": "1"},
        timeout=5.0,
        retries=2,
        bypass_proxy=True,
    )
    for item in ((data or {}).get("data") or {}).get("fastNewsList") or []:
        title = str(item.get("title") or item.get("summary") or "").strip()
        if not title:
            continue
        if any(k in title for k in POLICY_KEYWORDS):
            news.append({
                "time": str(item.get("showTime") or "")[:16],
                "title": title[:140],
                "source": "东方财富 7×24 快讯",
                "tag": "央行/货币" if any(k in title for k in ("央行", "逆回购", "MLF", "降准", "降息", "LPR", "公开市场"))
                else "监管/政策" if any(k in title for k in ("证监会", "国务院", "发改委", "财政部", "政治局"))
                else "海外/宏观",
            })

    # 2. Local processed geopolitical/macro cache fallback
    if project_root:
        proc = Path(project_root) / "data_cache" / "processed"
        files = sorted(proc.glob("geopolitical_events_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if files and len(news) < 6:
            try:
                payload = json.loads(files[0].read_text(encoding="utf-8"))
                items = payload.get("events") or payload.get("items") or payload.get("articles") or []
                for it in items[:10]:
                    if not isinstance(it, dict):
                        continue
                    t = str(it.get("title") or it.get("headline") or "").strip()
                    if t:
                        news.append({
                            "time": str(it.get("published_at") or it.get("date") or payload.get("date") or "")[:16],
                            "title": t[:140],
                            "source": str(it.get("source") or "本地宏观要闻缓存"),
                            "tag": "地缘/宏观缓存",
                        })
            except Exception:
                pass

    # Deduplicate by title
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for n in news:
        key = n["title"][:40]
        if key in seen:
            continue
        seen.add(key)
        deduped.append(n)
    return deduped[:10]


def _latest_trading_date_ms(a_share_client: ResearchMCP) -> tuple[int | None, str]:
    now = datetime.now(SHANGHAI)
    start = (now - timedelta(days=15)).strftime("%Y-%m-%d")
    end = now.strftime("%Y-%m-%d")
    try:
        res = a_share_client.call("get_a_share_calendar_trading_days", {"start_date": start, "end_date": end})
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
        return len(data.get("item") or [])
    except Exception:
        return None


def _extract_max_ladder(a_share_client: ResearchMCP, date_ms: int | None) -> int | None:
    params: dict[str, Any] = {}
    if date_ms:
        params["date_ms"] = date_ms
    try:
        res = a_share_client.call("get_a_share_special_data_limit_up_ladder", params)
        data = res.get("data") or {}
        items = data.get("item") or data.get("ladder") or []
        max_board = 0
        for row in items:
            if isinstance(row, dict):
                for key in ("continue_day_cnt", "high_days", "days", "board_count", "level", "cnt"):
                    val = row.get(key)
                    if isinstance(val, (int, float)) and int(val) > max_board:
                        max_board = int(val)
        return max_board if max_board > 0 else None
    except Exception:
        return None


def _extract_hot_stocks(a_share_client: ResearchMCP) -> list[str]:
    try:
        res = a_share_client.call("get_a_share_special_data_hot_stock_list", {"page": 1, "size": 5})
        items = (res.get("data") or {}).get("item") or []
        names = []
        for row in items[:5]:
            if isinstance(row, dict):
                name = row.get("name") or row.get("stock_name") or row.get("thscode")
                if name:
                    names.append(str(name))
        return names
    except Exception:
        return []


def _section_fetched_at(base_payload: dict[str, Any], section: str) -> str:
    meta = base_payload.get("section_meta") or {}
    entry = meta.get(section) or {}
    return str(entry.get("fetched_at") or base_payload.get("fetched_at") or "")


def fetch_macro_thermometer(
    *,
    force: bool = False,
    refresh_mode: str | None = None,
    bypass_cooldown: bool = False,
    home=None,
    db=None,
    project_root: Path | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Fetch Dual-Thermometer payload with market-session-aware tiered caching.

    - Tier 0 (policy_news): always refreshed per run (30s anti-double-click debounce).
    - Tier 1 (indices, limit-up sentiment): short intraday TTL, frozen after A-share close (15:05).
    - Tier 2 (PBOC OMO, Margin RZRQ, CN/US Bonds): reused once latest scheduled release date is loaded.
    - Tier 3 (VIX/DXY/USDCNY/US10Y): NY weekend freeze + 15-min weekday TTL; missing keys retried individually.
    """
    mode = normalize_refresh_mode(refresh_mode, force=force)
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        cached = _MACRO_CACHE["data"]
        age = now_mono - _MACRO_CACHE["ts"]
        if cached is not None and not bypass_cooldown:
            if mode == "force_all" and age < _MACRO_FORCE_COOLDOWN_SECONDS:
                return copy.deepcopy(cached)
            if mode != "force_all" and age < _NEWS_DEBOUNCE_SECONDS and now is None:
                return copy.deepcopy(cached)

    with _FETCH_LOCK:
        now_mono = time.monotonic()
        with _CACHE_LOCK:
            cached = _MACRO_CACHE["data"]
            age = now_mono - _MACRO_CACHE["ts"]
            if cached is not None and not bypass_cooldown:
                if mode == "force_all" and age < _MACRO_FORCE_COOLDOWN_SECONDS:
                    return copy.deepcopy(cached)
                if mode != "force_all" and age < _NEWS_DEBOUNCE_SECONDS and now is None:
                    return copy.deepcopy(cached)
        return _fetch_macro_thermometer_tiered(
            refresh_mode=mode,
            home=home,
            db=db,
            project_root=project_root,
            now=now,
        )


def _fetch_macro_thermometer_tiered(
    *,
    refresh_mode: str = "smart",
    home=None,
    db=None,
    project_root: Path | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    now_mono = time.monotonic()
    current_dt = shanghai_now(now)
    fetched_at = current_dt.isoformat(timespec="seconds")
    phase_info = a_share_market_phase(current_dt)

    history_rows = db.list_macro_snapshots(limit=260) if db is not None and hasattr(db, "list_macro_snapshots") else []
    db_prev = history_rows[0]["payload"] if history_rows else {}
    with _CACHE_LOCK:
        mem_prev = copy.deepcopy(_MACRO_CACHE["data"]) if isinstance(_MACRO_CACHE.get("data"), dict) else {}

    # Prefer the fresher payload between in-memory cache and persisted SQLite snapshot.
    prev_payload = mem_prev if str(mem_prev.get("fetched_at") or "") >= str(db_prev.get("fetched_at") or "") else db_prev

    configs = discover(home=home)
    gaps: list[str] = []
    sources: list[str] = []
    section_meta: dict[str, dict[str, Any]] = {}

    def _record_audit(key: str, label: str, tier: str, status: str, reason: str, ts: str) -> None:
        section_meta[key] = {
            "label": label,
            "tier": tier,
            "status": status,  # fetched | reused | fallback | missing
            "reason": reason,
            "fetched_at": ts,
        }

    # --- A1. Tonghuashun fuyao indices (Tier 1: A-share market hours) ---
    prev_indices = prev_payload.get("indices") if isinstance(prev_payload.get("indices"), list) else []
    prev_indices_ts = _section_fetched_at(prev_payload, "indices")
    reuse_idx, idx_reason = can_reuse_tier1_a_share(prev_indices_ts, current_dt, refresh_mode=refresh_mode)
    indices_rows: list[dict[str, Any]] = []
    if reuse_idx and len(prev_indices) >= len(CORE_INDICES) and any(r.get("last_price") is not None for r in prev_indices):
        indices_rows = copy.deepcopy(prev_indices)
        sources.append("同花顺指数 MCP（收盘/时段缓存）")
        _record_audit("indices", "A 股核心指数", "Tier 1", "reused", idx_reason, prev_indices_ts)
    else:
        if "fuyao-a-share-index" in configs:
            try:
                idx_client = ResearchMCP(configs["fuyao-a-share-index"], timeout=10)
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
                _record_audit("indices", "A 股核心指数", "Tier 1", "fetched", idx_reason, fetched_at)
            except (MCPError, Exception) as exc:
                gaps.append(f"同花顺指数快照获取失败：{exc}")
        if not indices_rows and prev_indices:
            indices_rows = copy.deepcopy(prev_indices)
            gaps.append("同花顺指数暂回退至最近成功快照")
            _record_audit("indices", "A 股核心指数", "Tier 1", "fallback", "实时拉取失败，回退最近快照", prev_indices_ts)
        elif not indices_rows:
            _record_audit("indices", "A 股核心指数", "Tier 1", "missing", "未配置或返回为空", "")

    by_code = {row["code"]: row for row in indices_rows}
    sh_turn = (by_code.get("000001.SH") or {}).get("turnover_yi")
    sz_turn = (by_code.get("399001.SZ") or {}).get("turnover_yi")
    total_turnover_yi = round(sh_turn + sz_turn, 2) if (sh_turn is not None and sz_turn is not None) else prev_payload.get("total_turnover_yi")

    def _spread(code_a: str, code_b: str) -> float | None:
        a = (by_code.get(code_a) or {}).get("change_pct")
        b = (by_code.get(code_b) or {}).get("change_pct")
        return round(a - b, 2) if (a is not None and b is not None) else None

    growth_vs_dividend = _spread("399006.SZ", "000015.SH")
    small_vs_large = _spread("000852.SH", "000300.SH")
    star_vs_hs300 = _spread("000688.SH", "000300.SH")

    # --- A2. Tonghuashun limit-up/sentiment (Tier 1: A-share market hours) ---
    prev_sent = prev_payload.get("sentiment") if isinstance(prev_payload.get("sentiment"), dict) else {}
    prev_sent_ts = _section_fetched_at(prev_payload, "sentiment")
    reuse_sent, sent_reason = can_reuse_tier1_a_share(prev_sent_ts, current_dt, refresh_mode=refresh_mode)
    sentiment: dict[str, Any] = {
        "trade_date": "",
        "limit_up_count": None,
        "limit_down_count": None,
        "limit_break_count": None,
        "seal_rate_pct": None,
        "max_ladder": None,
        "hot_stocks": [],
    }
    if reuse_sent and prev_sent.get("limit_up_count") is not None:
        sentiment = {**sentiment, **copy.deepcopy(prev_sent)}
        sources.append("同花顺 A股 MCP（收盘/时段缓存）")
        _record_audit("sentiment", "涨跌停与情绪池", "Tier 1", "reused", sent_reason, prev_sent_ts)
    else:
        if "fuyao-a-share" in configs:
            try:
                a_client = ResearchMCP(configs["fuyao-a-share"], timeout=10)
                lu = _pool_total(a_client, "get_a_share_special_data_limit_up_pool", None)
                ld = _pool_total(a_client, "get_a_share_special_data_limit_down_pool", None)
                lb = _pool_total(a_client, "get_a_share_special_data_limit_break_pool", None)
                trade_date = current_dt.strftime("%Y-%m-%d")
                date_ms = None
                if (lu or 0) == 0 and (ld or 0) == 0:
                    date_ms, trade_date = _latest_trading_date_ms(a_client)
                    lu = _pool_total(a_client, "get_a_share_special_data_limit_up_pool", date_ms)
                    ld = _pool_total(a_client, "get_a_share_special_data_limit_down_pool", date_ms)
                    lb = _pool_total(a_client, "get_a_share_special_data_limit_break_pool", date_ms)
                seal_rate = round(lu / (lu + lb) * 100, 1) if (lu is not None and lb is not None and (lu + lb) > 0) else None
                max_ladder = _extract_max_ladder(a_client, date_ms)
                hot_stocks = _extract_hot_stocks(a_client)
                sentiment = {
                    "trade_date": trade_date,
                    "limit_up_count": lu,
                    "limit_down_count": ld,
                    "limit_break_count": lb,
                    "seal_rate_pct": seal_rate,
                    "max_ladder": max_ladder,
                    "hot_stocks": hot_stocks,
                }
                sources.append("同花顺 A股 MCP")
                _record_audit("sentiment", "涨跌停与情绪池", "Tier 1", "fetched", sent_reason, fetched_at)
            except Exception as exc:
                gaps.append(f"同花顺涨跌停情绪池获取失败：{exc}")
        if sentiment["limit_up_count"] is None and prev_sent:
            sentiment = {**sentiment, **copy.deepcopy(prev_sent)}
            _record_audit("sentiment", "涨跌停与情绪池", "Tier 1", "fallback", "实时拉取失败，回退最近快照", prev_sent_ts)
        elif sentiment["limit_up_count"] is None:
            _record_audit("sentiment", "涨跌停与情绪池", "Tier 1", "missing", "未配置或返回为空", "")

    # --- B. Broad Macro & News (Tier-aware parallel fetch: only fetch stale/missing items + ALWAYS fetch Tier 0 news) ---
    prev_bm = prev_payload.get("broad_macro") if isinstance(prev_payload.get("broad_macro"), dict) else {}
    prev_ms = prev_payload.get("market_sentiment") if isinstance(prev_payload.get("market_sentiment"), dict) else {}

    prev_bonds = prev_bm.get("bonds") if isinstance(prev_bm.get("bonds"), dict) else {}
    prev_bonds_ts = _section_fetched_at(prev_payload, "bonds")
    reuse_bonds, bonds_reason = can_reuse_tier2_daily_release(
        prev_bonds.get("date"), prev_bonds_ts, current_dt, kind="bonds", refresh_mode=refresh_mode
    )
    need_bonds = not (reuse_bonds and prev_bonds.get("cn10y") is not None)

    prev_global = prev_bm.get("global_anchors") if isinstance(prev_bm.get("global_anchors"), dict) else {}
    prev_global_ts = _section_fetched_at(prev_payload, "global_anchors")
    reuse_global, global_reason = can_reuse_tier3_overseas(
        prev_global_ts, current_dt, continuous=True, refresh_mode=refresh_mode
    )
    all_global_present = all(
        isinstance(prev_global.get(k), dict) and prev_global[k].get("value") is not None and not prev_global[k].get("cached_fallback")
        for k in ("vix", "dxy", "usdcny")
    )
    need_global = not (reuse_global and all_global_present)

    prev_margin = prev_ms.get("margin") if isinstance(prev_ms.get("margin"), dict) else {}
    prev_margin_ts = _section_fetched_at(prev_payload, "margin")
    reuse_margin, margin_reason = can_reuse_tier2_daily_release(
        prev_margin.get("date"), prev_margin_ts, current_dt, kind="margin", refresh_mode=refresh_mode
    )
    need_margin = not (reuse_margin and prev_margin.get("total_balance_yi") is not None)

    # Check manual PBOC OMO calibration before deciding whether auto fetch is needed
    manual_omo = None
    if db is not None and hasattr(db, "get_setting"):
        raw_manual = db.get_setting("pboc_omo_latest", "")
        if raw_manual:
            try:
                manual_omo = json.loads(raw_manual)
            except json.JSONDecodeError:
                manual_omo = None

    prev_omo = prev_bm.get("pboc_omo") if isinstance(prev_bm.get("pboc_omo"), dict) else {}
    best_cached_omo = manual_omo if (manual_omo and str(manual_omo.get("date") or "") >= str(prev_omo.get("date") or "")) else prev_omo
    prev_omo_ts = _section_fetched_at(prev_payload, "pboc_omo")
    reuse_omo, omo_reason = can_reuse_tier2_daily_release(
        (best_cached_omo or {}).get("date"), prev_omo_ts, current_dt, kind="pboc_omo", refresh_mode=refresh_mode
    )
    need_omo = not (reuse_omo and (best_cached_omo or {}).get("net_injection_yi") is not None)

    # Tier 0: Policy news is ALWAYS fetched fresh on every uncached run (even in news_only mode).
    bonds: dict[str, Any] = {}
    global_anchors: dict[str, Any] = {}
    margin: dict[str, Any] = {}
    pboc_omo: dict[str, Any] | None = None
    policy_news: list[dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_bonds = pool.submit(_fetch_bond_yields) if need_bonds else None
        f_global = pool.submit(_fetch_global_market_anchors) if need_global else None
        f_margin = pool.submit(_fetch_margin_rzrq) if need_margin else None
        f_omo = pool.submit(_fetch_pboc_omo_auto) if need_omo else None
        f_news = pool.submit(_fetch_policy_news, project_root)

        if f_bonds is not None:
            bonds = f_bonds.result() or {}
        if f_global is not None:
            global_anchors = f_global.result() or {}
        if f_margin is not None:
            margin = f_margin.result() or {}
        if f_omo is not None:
            pboc_omo = f_omo.result()
        policy_news = f_news.result() or []

    # Reconcile Bonds (validate date window on both fresh fetch and cache reuse)
    if not need_bonds:
        bonds = copy.deepcopy(prev_bonds)
        bonds.pop("cached_fallback", None)
        b_chk = validate_fresh_tier2_date(bonds.get("date"), "bonds", current_dt)
        b_stale = (not b_chk["fresh"]) or is_stale_reuse_reason(bonds_reason)
        bonds["stale"] = b_stale
        if b_stale:
            bonds["stale_reason"] = b_chk["reason"]
        sources.append("东方财富中美国债（日频缓存）")
        _record_audit("bonds", "中美国债收益率", "Tier 2", "stale" if b_stale else "reused", b_chk["reason"] if b_stale else bonds_reason, prev_bonds_ts)
    elif bonds:
        b_chk = validate_fresh_tier2_date(bonds.get("date"), "bonds", current_dt)
        bonds["stale"] = not b_chk["fresh"]
        if bonds["stale"]:
            bonds["stale_reason"] = b_chk["reason"]
        sources.append("东方财富中美国债")
        _record_audit("bonds", "中美国债收益率", "Tier 2", "stale" if bonds["stale"] else "fetched", b_chk["reason"] if bonds["stale"] else bonds_reason, fetched_at)
    elif prev_bonds:
        bonds = {**copy.deepcopy(prev_bonds), "cached_fallback": True, "stale": True}
        _record_audit("bonds", "中美国债收益率", "Tier 2", "fallback", f"拉取失败，回退历史缓存（数据日 {prev_bonds.get('date') or '--'}）", prev_bonds_ts)
    else:
        _record_audit("bonds", "中美国债收益率", "Tier 2", "missing", "未获取到国债数据", "")

    # Reconcile Global Anchors
    global_stale_reuse = False
    if not need_global:
        global_anchors = copy.deepcopy(prev_global)
        global_stale_reuse = is_stale_reuse_reason(global_reason)
        if global_stale_reuse:
            for k in ("vix", "dxy", "usdcny", "us10y_yf"):
                if isinstance(global_anchors.get(k), dict):
                    global_anchors[k]["stale"] = True
        sources.append("海外定价锚（时段缓存）")
        _record_audit("global_anchors", "海外定价锚 (VIX/DXY/CNY)", "Tier 3", "stale" if global_stale_reuse else "reused", global_reason, prev_global_ts)
    else:
        fetched_any_global = bool(global_anchors)
        for k in ("vix", "dxy", "usdcny", "us10y_yf"):
            if k not in global_anchors and k in prev_global:
                global_anchors[k] = {**copy.deepcopy(prev_global[k]), "cached_fallback": True}
        if fetched_any_global:
            sources.append("海外定价锚 (VIX/DXY/CNY)")
            _record_audit("global_anchors", "海外定价锚 (VIX/DXY/CNY)", "Tier 3", "fetched", global_reason, fetched_at)
        elif global_anchors:
            sources.append("海外定价锚 (VIX/DXY/CNY)")
            _record_audit("global_anchors", "海外定价锚 (VIX/DXY/CNY)", "Tier 3", "fallback", "实时拉取失败，回退历史缓存", prev_global_ts)
        else:
            _record_audit("global_anchors", "海外定价锚 (VIX/DXY/CNY)", "Tier 3", "missing", "未获取到海外锚数据", "")

    # Cross-fill US10Y if bond API missed it
    if bonds.get("us10y") is None and (global_anchors.get("us10y_yf") or {}).get("value") is not None:
        bonds["us10y"] = global_anchors["us10y_yf"]["value"]
        if (global_anchors.get("us10y_yf") or {}).get("cached_fallback"):
            bonds["us10y_cached_fallback"] = True
        if bonds.get("cn10y") is not None:
            bonds["cn_us_spread_bp"] = round((bonds["cn10y"] - bonds["us10y"]) * 100, 1)

    # Reconcile Margin (validate date window on both fresh fetch and cache reuse)
    if not need_margin:
        margin = copy.deepcopy(prev_margin)
        margin.pop("cached_fallback", None)
        m_chk = validate_fresh_tier2_date(margin.get("date"), "margin", current_dt)
        m_stale = (not m_chk["fresh"]) or is_stale_reuse_reason(margin_reason)
        margin["stale"] = m_stale
        if m_stale:
            margin["stale_reason"] = m_chk["reason"]
        sources.append("东方财富两融（日频缓存）")
        _record_audit("margin", "全市场两融余额", "Tier 2", "stale" if m_stale else "reused", m_chk["reason"] if m_stale else margin_reason, prev_margin_ts)
    elif margin:
        m_chk = validate_fresh_tier2_date(margin.get("date"), "margin", current_dt)
        margin["stale"] = not m_chk["fresh"]
        if margin["stale"]:
            margin["stale_reason"] = m_chk["reason"]
        sources.append("东方财富两融")
        _record_audit("margin", "全市场两融余额", "Tier 2", "stale" if margin["stale"] else "fetched", m_chk["reason"] if margin["stale"] else margin_reason, fetched_at)
    elif prev_margin:
        margin = {**copy.deepcopy(prev_margin), "cached_fallback": True, "stale": True}
        _record_audit("margin", "全市场两融余额", "Tier 2", "fallback", f"拉取失败，回退历史缓存（数据日 {prev_margin.get('date') or '--'}）", prev_margin_ts)
    else:
        _record_audit("margin", "全市场两融余额", "Tier 2", "missing", "未获取到两融数据", "")

    # Reconcile PBOC OMO (manual override > fresh auto > cached)
    if not need_omo and best_cached_omo:
        pboc_omo = copy.deepcopy(best_cached_omo)
        pboc_omo.pop("cached_fallback", None)
        o_chk = validate_fresh_tier2_date(pboc_omo.get("date"), "pboc_omo", current_dt)
        o_stale = (not o_chk["fresh"]) or is_stale_reuse_reason(omo_reason)
        pboc_omo["stale"] = o_stale
        if o_stale:
            pboc_omo["stale_reason"] = o_chk["reason"]
        sources.append("央行 OMO 逆回购（当日复用）")
        _record_audit("pboc_omo", "央行 OMO 逆回购", "Tier 2", "stale" if o_stale else "reused", o_chk["reason"] if o_stale else omo_reason, prev_omo_ts or fetched_at)
    else:
        if manual_omo and (not pboc_omo or str(manual_omo.get("date") or "") >= str(pboc_omo.get("date") or "")):
            pboc_omo = copy.deepcopy(manual_omo)
            o_chk = validate_fresh_tier2_date(pboc_omo.get("date"), "pboc_omo", current_dt)
            pboc_omo["stale"] = not o_chk["fresh"]
            if pboc_omo["stale"]:
                pboc_omo["stale_reason"] = o_chk["reason"]
            sources.append("央行 OMO 逆回购（手动校准）")
            _record_audit("pboc_omo", "央行 OMO 逆回购", "Tier 2", "stale" if pboc_omo["stale"] else "reused", o_chk["reason"] if pboc_omo["stale"] else "采用用户手动校准值", fetched_at)
        elif pboc_omo:
            o_chk = validate_fresh_tier2_date(pboc_omo.get("date"), "pboc_omo", current_dt)
            pboc_omo["stale"] = not o_chk["fresh"]
            if pboc_omo["stale"]:
                pboc_omo["stale_reason"] = o_chk["reason"]
            sources.append("央行 OMO 逆回购（自动解析，供核验）")
            _record_audit("pboc_omo", "央行 OMO 逆回购", "Tier 2", "stale" if pboc_omo["stale"] else "fetched", o_chk["reason"] if pboc_omo["stale"] else omo_reason, fetched_at)
        elif prev_omo and prev_omo.get("net_injection_yi") is not None:
            pboc_omo = {**copy.deepcopy(prev_omo), "cached_fallback": True, "stale": True}
            sources.append("央行 OMO 逆回购（缓存回退）")
            _record_audit("pboc_omo", "央行 OMO 逆回购", "Tier 2", "fallback", f"当日暂未抓到，回退历史缓存（数据日 {prev_omo.get('date') or '--'}）", prev_omo_ts)
        else:
            pboc_omo = {
                "date": "",
                "injection_yi": None,
                "maturity_yi": None,
                "net_injection_yi": None,
                "rate_pct": None,
                "headline": "当日央行公开市场逆回购净投放暂未抓到，可在卡片点击「校准央行 OMO」手动补录",
                "source": "待采集/待校准",
            }
            gaps.append("央行公开市场逆回购（OMO）当日净投放未抓到，支持页面一键校准")
            _record_audit("pboc_omo", "央行 OMO 逆回购", "Tier 2", "missing", "当日 OMO 尚未抓到", "")

    # Reconcile Policy News (Tier 0 always fresh)
    if policy_news:
        sources.append("东方财富 7×24 政策快讯（实时）")
        _record_audit("policy_news", "央行/政策实时快讯", "Tier 0", "fetched", "实时资讯每次推演必重拉", fetched_at)
    elif prev_bm.get("policy_news"):
        policy_news = copy.deepcopy(prev_bm["policy_news"])
        _record_audit("policy_news", "央行/政策实时快讯", "Tier 0", "fallback", "实时快讯请求为空，暂显上次快讯", _section_fetched_at(prev_payload, "policy_news"))
    else:
        _record_audit("policy_news", "央行/政策实时快讯", "Tier 0", "missing", "未拉取到政策快讯", "")

    # --- C. Transparent Scoring: Thermometer 1 (Broad Macro & Liquidity) ---
    thresholds = load_thermometer_thresholds(project_root)
    mult_cfg = thresholds.get("freshness_multipliers") or {"fresh": 1.0, "stale": 0.5, "cached_fallback": 0.5}
    bm_cfg = thresholds.get("broad_macro") or {}
    bm_weights = bm_cfg.get("weights") or {}
    bm_regimes = bm_cfg.get("regimes") or {}
    ms_cfg = thresholds.get("market_sentiment") or {}
    ms_weights = ms_cfg.get("weights") or {}
    ms_regimes = ms_cfg.get("regimes") or {}

    macro_components: list[dict[str, Any]] = []
    macro_fallback_components: list[str] = []
    macro_stale_components: list[str] = []
    macro_weighted_sum = 0.0
    macro_weight_total = 0.0
    macro_effective_coverage = 0.0

    def _add_macro_comp(
        name: str,
        display: str,
        score: float,
        weight: float,
        source: str,
        note: str,
        *,
        is_fallback: bool = False,
        is_stale: bool = False,
        data_date: str = "",
    ) -> None:
        nonlocal macro_weighted_sum, macro_weight_total, macro_effective_coverage
        s_clamped = round(max(5.0, min(95.0, score)), 1)
        if is_fallback:
            status_tag = "cached_fallback"
            mult = float(mult_cfg.get("cached_fallback", 0.5))
            macro_fallback_components.append(name)
            suffix = f" [缓存回退·数据日 {data_date or '--'}，权重折减至 {int(mult * 100)}%]"
        elif is_stale:
            status_tag = "stale"
            mult = float(mult_cfg.get("stale", 0.5))
            macro_stale_components.append(name)
            suffix = f" [数据滞后·数据日 {data_date or '--'}，权重折减至 {int(mult * 100)}%]"
        else:
            status_tag = "fresh"
            mult = float(mult_cfg.get("fresh", 1.0))
            suffix = ""
        eff_weight = round(weight * mult, 4)
        macro_components.append({
            "name": name,
            "value": display,
            "score": s_clamped,
            "weight": eff_weight,
            "base_weight": weight,
            "freshness": status_tag,
            "data_date": data_date,
            "source": source,
            "note": f"{note}{suffix}",
        })
        macro_weighted_sum += s_clamped * eff_weight
        macro_weight_total += eff_weight
        macro_effective_coverage += eff_weight

    net_omo = _to_float(pboc_omo.get("net_injection_yi"))
    if net_omo is not None:
        omo_score = 55.0 + (net_omo / 5000.0) * 30.0
        auto_tag = "（自动解析，供核验）" if pboc_omo.get("auto_parsed") else ""
        _add_macro_comp(
            "央行逆回购净投放",
            f"{'+' if net_omo > 0 else ''}{net_omo:.0f} 亿",
            omo_score,
            float(bm_weights.get("pboc_omo", 0.25)),
            pboc_omo.get("source") or "央行 OMO",
            f"投放 {pboc_omo.get('injection_yi') if pboc_omo.get('injection_yi') is not None else '--'} 亿 / 到期 {pboc_omo.get('maturity_yi') if pboc_omo.get('maturity_yi') is not None else '--'} 亿{auto_tag}",
            is_fallback=bool(pboc_omo.get("cached_fallback")),
            is_stale=bool(pboc_omo.get("stale")),
            data_date=str(pboc_omo.get("date") or ""),
        )

    cn10y = _to_float(bonds.get("cn10y"))
    if cn10y is not None:
        cn_score = 50.0 + (2.5 - cn10y) * 25.0
        _add_macro_comp(
            "中国 10Y 国债收益率",
            f"{cn10y:.2f}%",
            cn_score,
            float(bm_weights.get("cn10y", 0.20)),
            bonds.get("source") or "中债",
            "利率偏低代表国内货币环境偏宽松",
            is_fallback=bool(bonds.get("cached_fallback")),
            is_stale=bool(bonds.get("stale")),
            data_date=str(bonds.get("date") or ""),
        )

    us10y = _to_float(bonds.get("us10y"))
    if us10y is not None:
        us_score = 65.0 - (us10y - 3.8) * 25.0
        _add_macro_comp(
            "美国 10Y 美债收益率",
            f"{us10y:.2f}%",
            us_score,
            float(bm_weights.get("us10y", 0.20)),
            "中美国债/Yahoo",
            "全球无风险估值锚，高位压制成长股折现率",
            is_fallback=bool(bonds.get("cached_fallback") or bonds.get("us10y_cached_fallback")),
            is_stale=bool(bonds.get("stale")),
            data_date=str(bonds.get("date") or ""),
        )

    vix_obj = global_anchors.get("vix") or {}
    vix_val = _to_float(vix_obj.get("value"))
    if vix_val is not None:
        vix_score = 82.0 - (vix_val - 12.0) * 2.7
        _add_macro_comp(
            "VIX 恐慌指数",
            f"{vix_val:.2f}",
            vix_score,
            float(bm_weights.get("vix", 0.20)),
            "CBOE / Yahoo",
            "<15 乐观，15–20 正常，>25 海外恐慌",
            is_fallback=bool(vix_obj.get("cached_fallback")),
            is_stale=bool(vix_obj.get("stale") or global_stale_reuse),
            data_date=str(vix_obj.get("date") or ""),
        )

    cny_obj = global_anchors.get("usdcny") or {}
    cny_val = _to_float(cny_obj.get("value"))
    if cny_val is not None:
        cny_score = 55.0 + (7.10 - cny_val) * 60.0
        _add_macro_comp(
            "美元兑人民币",
            f"{cny_val:.3f}",
            cny_score,
            float(bm_weights.get("usdcny", 0.15)),
            "Yahoo Finance",
            "人民币企稳升值利好北向与港股流动性",
            is_fallback=bool(cny_obj.get("cached_fallback")),
            is_stale=bool(cny_obj.get("stale") or global_stale_reuse),
            data_date=str(cny_obj.get("date") or ""),
        )

    macro_expected_names = ("央行逆回购净投放", "中国 10Y 国债收益率", "美国 10Y 美债收益率", "VIX 恐慌指数", "美元兑人民币")
    present_macro_names = {c["name"] for c in macro_components}
    macro_missing = [n for n in macro_expected_names if n not in present_macro_names]
    macro_missing.extend(f"{n}(缓存回退)" for n in macro_fallback_components)
    macro_coverage = round(min(1.0, macro_effective_coverage), 2)
    macro_degraded = macro_coverage < float(bm_cfg.get("degraded_coverage_threshold", 0.50))

    broad_macro_score = round(macro_weighted_sum / macro_weight_total, 1) if macro_weight_total > 0 else None
    if broad_macro_score is None:
        macro_regime = "数据不足"
    elif broad_macro_score >= float(bm_regimes.get("loose_min", 68.0)):
        macro_regime = "宏观流动性偏宽松"
    elif broad_macro_score >= float(bm_regimes.get("neutral_min", 52.0)):
        macro_regime = "宏观中性偏暖（外紧内松）" if (us10y and us10y >= 4.5 and cn10y and cn10y <= 2.0) else "宏观中性平衡"
    elif broad_macro_score >= float(bm_regimes.get("tight_min", 38.0)):
        macro_regime = "宏观偏紧 · 估值承压"
    else:
        macro_regime = "外部恐慌 / 流动性收紧警示"
    if macro_degraded and broad_macro_score is not None:
        macro_regime = f"{macro_regime}（有效覆盖度 {int(macro_coverage * 100)}% 不足，仅供参考）"
    elif (macro_fallback_components or macro_stale_components) and broad_macro_score is not None:
        macro_regime = f"{macro_regime}（含缓存回退/滞后降权项）"

    # --- D. Transparent Scoring: Thermometer 2 (A-Share Market Sentiment, THS/EM style) ---
    sent_components: list[dict[str, Any]] = []
    sent_fallback_components: list[str] = []
    sent_stale_components: list[str] = []
    sent_weighted_sum = 0.0
    sent_weight_total = 0.0
    sent_effective_coverage = 0.0
    hist_turnovers = [_to_float(r["payload"].get("total_turnover_yi")) for r in history_rows]
    hist_seals = [_to_float((r["payload"].get("sentiment") or {}).get("seal_rate_pct")) for r in history_rows]
    a_share_stale = (reuse_idx and is_stale_reuse_reason(idx_reason)) or (reuse_sent and is_stale_reuse_reason(sent_reason))

    def _add_sent_comp(
        name: str,
        display: str,
        score: float,
        weight: float,
        source: str,
        note: str,
        *,
        is_fallback: bool = False,
        is_stale: bool = False,
        data_date: str = "",
        count_in_coverage: bool = True,
    ) -> None:
        nonlocal sent_weighted_sum, sent_weight_total, sent_effective_coverage
        s_clamped = round(max(5.0, min(95.0, score)), 1)
        if is_fallback:
            status_tag = "cached_fallback"
            mult = float(mult_cfg.get("cached_fallback", 0.5))
            sent_fallback_components.append(name)
            suffix = f" [缓存回退·数据日 {data_date or '--'}，权重折减至 {int(mult * 100)}%]"
        elif is_stale:
            status_tag = "stale"
            mult = float(mult_cfg.get("stale", 0.5))
            sent_stale_components.append(name)
            suffix = f" [数据滞后·数据日 {data_date or '--'}，权重折减至 {int(mult * 100)}%]"
        else:
            status_tag = "fresh"
            mult = float(mult_cfg.get("fresh", 1.0))
            suffix = ""
        eff_weight = round(weight * mult, 4)
        sent_components.append({
            "name": name,
            "value": display,
            "score": s_clamped,
            "weight": eff_weight,
            "base_weight": weight,
            "freshness": status_tag,
            "data_date": data_date,
            "source": source,
            "note": f"{note}{suffix}",
        })
        sent_weighted_sum += s_clamped * eff_weight
        sent_weight_total += eff_weight
        if count_in_coverage:
            sent_effective_coverage += eff_weight

    if total_turnover_yi is not None:
        pct_s, n_days = _percentile_score(total_turnover_yi, [v for v in hist_turnovers if v is not None])
        vol_score = pct_s if pct_s is not None else max(15.0, min(92.0, 20.0 + (total_turnover_yi - 6000.0) / 14000.0 * 65.0))
        note = f"历史 {n_days} 日滚动分位" if pct_s is not None else f"基准映射（历史已累积 {n_days} 天，满 10 天自动切滚动分位）"
        _add_sent_comp("全 A 两市成交额", f"{total_turnover_yi:,.0f} 亿", vol_score, float(ms_weights.get("turnover", 0.25)), "同花顺指数 MCP", note, is_stale=a_share_stale)

    if sentiment["limit_up_count"] is not None and sentiment["limit_down_count"] is not None:
        lu_n, ld_n = sentiment["limit_up_count"], sentiment["limit_down_count"]
        ratio_score = lu_n / max(1, lu_n + ld_n) * 100.0
        _add_sent_comp("涨跌停广度比", f"{lu_n} 涨 / {ld_n} 跌", ratio_score, float(ms_weights.get("limit_ratio", 0.25)), "同花顺 A股 MCP", "涨停占涨跌停总数比例，反映短线赚钱效应", is_stale=a_share_stale)

    if sentiment["seal_rate_pct"] is not None:
        pct_seal, n_days = _percentile_score(sentiment["seal_rate_pct"], [v for v in hist_seals if v is not None])
        seal_score = pct_seal if pct_seal is not None else float(sentiment["seal_rate_pct"])
        _add_sent_comp("涨停封板率", f"{sentiment['seal_rate_pct']}%", seal_score, float(ms_weights.get("seal_rate", 0.20)), "同花顺 A股 MCP", f"炸板 {sentiment.get('limit_break_count') or 0} 家", is_stale=a_share_stale)

    if sentiment.get("max_ladder") is not None:
        lad = int(sentiment["max_ladder"])
        lad_score = min(95.0, max(15.0, lad * 13.0))
        _add_sent_comp("最高连板高度", f"{lad} 连板", lad_score, float(ms_weights.get("max_ladder", 0.15)), "同花顺连板天梯", "反映活跃资金接力高度与风险偏好", is_stale=a_share_stale)

    rz_net = _to_float(margin.get("net_buy_yi"))
    if rz_net is not None:
        rz_score = 50.0 + (rz_net / 120.0) * 35.0
        _add_sent_comp(
            "单日融资净买入",
            f"{'+' if rz_net > 0 else ''}{rz_net:.1f} 亿",
            rz_score,
            float(ms_weights.get("margin_net_buy", 0.15)),
            "东方财富两融",
            f"两融总余额 {margin.get('total_balance_yi') or '--'} 亿",
            is_fallback=bool(margin.get("cached_fallback")),
            is_stale=bool(margin.get("stale")),
            data_date=str(margin.get("date") or ""),
        )

    hs300_chg = (by_code.get("000300.SH") or {}).get("change_pct")
    if hs300_chg is not None and not sent_components:
        _add_sent_comp("沪深300涨跌", f"{hs300_chg:+.2f}%", 50.0 + hs300_chg * 14.0, 1.0, "同花顺指数 MCP", "基础兜底指标", count_in_coverage=False)

    sent_expected_names = ("全 A 两市成交额", "涨跌停广度比", "涨停封板率", "最高连板高度", "单日融资净买入")
    present_sent_names = {c["name"] for c in sent_components}
    sent_missing = [n for n in sent_expected_names if n not in present_sent_names]
    sent_missing.extend(f"{n}(缓存回退)" for n in sent_fallback_components)
    sent_coverage = round(min(1.0, sent_effective_coverage), 2)
    sent_degraded = sent_coverage < float(ms_cfg.get("degraded_coverage_threshold", 0.50))

    sentiment_score = round(sent_weighted_sum / sent_weight_total, 1) if sent_weight_total > 0 else None
    if sentiment_score is None:
        sent_regime = "数据不足"
        style_hint = "等待市场情绪数据连接"
    elif sentiment_score < float(ms_regimes.get("ice_max", 25.0)):
        sent_regime = "情绪冰点区"
        style_hint = "逆向左侧性价比高 · 严控杀跌"
    elif sentiment_score < float(ms_regimes.get("cold_max", 45.0)):
        sent_regime = "偏冷谨慎"
        style_hint = "红利防御与低位优质股占优"
    elif sentiment_score < float(ms_regimes.get("warm_max", 68.0)):
        sent_regime = "温和偏暖"
        style_hint = "景气主线结构性进攻"
    elif sentiment_score < float(ms_regimes.get("hot_max", 82.0)):
        sent_regime = "情绪高涨"
        style_hint = "成长与弹性活跃 · 警惕追高拥挤"
    else:
        sent_regime = "情绪过热警示"
        style_hint = "防范短期高位分歧与获利回吐"
    if sent_degraded and sentiment_score is not None:
        sent_regime = f"{sent_regime}（有效覆盖度 {int(sent_coverage * 100)}% 不足，仅供参考）"

    reused_count = sum(1 for item in section_meta.values() if item["status"] == "reused")
    fetched_count = sum(1 for item in section_meta.values() if item["status"] == "fetched")
    stale_count = sum(1 for item in section_meta.values() if item["status"] in {"stale", "fallback"})
    result = {
        "version": THERMOMETER_VERSION,
        "threshold_version": str(thresholds.get("version") or "2.2.0"),
        "fetched_at": fetched_at,
        "sources": list(dict.fromkeys(sources)),
        "status": "loaded" if (indices_rows or bonds) else "partial",
        "section_meta": section_meta,
        "refresh_audit": {
            "refresh_mode": refresh_mode,
            "market_phase": phase_info,
            "reused_count": reused_count,
            "fetched_count": fetched_count,
            "stale_or_fallback_count": stale_count,
            "items": section_meta,
        },
        # Legacy top-level fields preserved for compatibility (now represent A-share sentiment)
        "temperature": sentiment_score,
        "regime": sent_regime,
        "style_hint": style_hint,
        "total_turnover_yi": total_turnover_yi,
        "style_spreads": {
            "growth_vs_dividend_pp": growth_vs_dividend,
            "small_vs_large_pp": small_vs_large,
            "star_vs_hs300_pp": star_vs_hs300,
        },
        "sentiment": sentiment,
        "indices": indices_rows,
        # New Dual-Thermometer structured sections
        "broad_macro": {
            "score": broad_macro_score,
            "regime": macro_regime,
            "coverage": macro_coverage,
            "degraded": macro_degraded,
            "missing_components": macro_missing,
            "fallback_components": macro_fallback_components,
            "stale_components": macro_stale_components,
            "pboc_omo": pboc_omo,
            "bonds": bonds,
            "global_anchors": global_anchors,
            "policy_news": policy_news,
            "components": macro_components,
        },
        "market_sentiment": {
            "score": sentiment_score,
            "regime": sent_regime,
            "style_hint": style_hint,
            "coverage": sent_coverage,
            "degraded": sent_degraded,
            "missing_components": sent_missing,
            "fallback_components": sent_fallback_components,
            "stale_components": sent_stale_components,
            "history_days": len(history_rows),
            "margin": margin,
            "sentiment": sentiment,
            "components": sent_components,
        },
        "data_gaps": gaps,
    }

    if db is not None and hasattr(db, "save_macro_snapshot") and (indices_rows or bonds):
        try:
            db.save_macro_snapshot(current_dt.date().isoformat(), result)
        except Exception:
            pass

    with _CACHE_LOCK:
        _MACRO_CACHE["ts"] = now_mono
        _MACRO_CACHE["data"] = copy.deepcopy(result)
    return result
