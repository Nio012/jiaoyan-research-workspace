from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")

VALID_REFRESH_MODES: tuple[str, ...] = ("smart", "news_only", "force_all")

# NYSE / Nasdaq full-day market closures (2025-2027) so holiday windows do not treat prior-day data as current.
US_MARKET_HOLIDAYS: frozenset[date] = frozenset({
    # 2025
    date(2025, 1, 1), date(2025, 1, 9), date(2025, 1, 20), date(2025, 2, 17),
    date(2025, 4, 18), date(2025, 5, 26), date(2025, 6, 19), date(2025, 7, 4),
    date(2025, 9, 1), date(2025, 11, 27), date(2025, 12, 25),
    # 2026
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    # 2027
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
})

# SSE / SZSE statutory weekday closures (2025-2027 fallback table; weekends are excluded separately).
CN_MARKET_HOLIDAYS: frozenset[date] = frozenset({
    # 2025
    date(2025, 1, 1),
    date(2025, 1, 28), date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),
    date(2025, 2, 3), date(2025, 2, 4),
    date(2025, 4, 4),
    date(2025, 5, 1), date(2025, 5, 2), date(2025, 5, 5),
    date(2025, 6, 2),
    date(2025, 10, 1), date(2025, 10, 2), date(2025, 10, 3),
    date(2025, 10, 6), date(2025, 10, 7), date(2025, 10, 8),
    # 2026
    date(2026, 1, 1), date(2026, 1, 2),
    date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19), date(2026, 2, 20), date(2026, 2, 23),
    date(2026, 4, 6),
    date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),
    date(2026, 6, 19),
    date(2026, 9, 25),
    date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5), date(2026, 10, 6), date(2026, 10, 7),
    # 2027
    date(2027, 1, 1),
    date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9), date(2027, 2, 10), date(2027, 2, 11), date(2027, 2, 12),
    date(2027, 4, 5),
    date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
    date(2027, 6, 9),
    date(2027, 9, 15),
    date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5), date(2027, 10, 6), date(2027, 10, 7),
})

RAW_FOLDERS = {
    "indexes": "eastmoney_index_batches",
    "industry": "eastmoney_rotation_batches",
    "overseas": "eastmoney_overseas_batches",
    "geopolitics": "eastmoney_geopolitical_batches",
}

A_SHARE_CLOSE_BUFFER = time(15, 5)
A_SHARE_MIDDAY_CLOSE = time(11, 30)
A_SHARE_OPEN_PREP = time(9, 15)


def normalize_refresh_mode(refresh_mode: str | None = None, *, force: bool = False) -> str:
    raw = str(refresh_mode or "").strip().lower()
    if raw in VALID_REFRESH_MODES:
        return raw
    if force:
        return "force_all"
    return "smart"


def is_us_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in US_MARKET_HOLIDAYS


def is_cn_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in CN_MARKET_HOLIDAYS


def previous_cn_trading_day(day: date) -> date:
    cursor = day - timedelta(days=1)
    while not is_cn_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


def as_aware_datetime(value: datetime | str | None, default_tz: ZoneInfo = SHANGHAI) -> datetime:
    if value is None:
        return datetime.now(default_tz)
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=default_tz)
    return parsed


def shanghai_now(value: datetime | str | None = None) -> datetime:
    return as_aware_datetime(value, SHANGHAI).astimezone(SHANGHAI)


def latest_cn_closed_trading_day(now: datetime | str | None = None) -> date:
    current = shanghai_now(now)
    today = current.date()
    if is_cn_trading_day(today) and current.timetz().replace(tzinfo=None) >= A_SHARE_CLOSE_BUFFER:
        return today
    return previous_cn_trading_day(today)


def latest_cn_close_cutoff(now: datetime | str | None = None) -> datetime:
    closed_day = latest_cn_closed_trading_day(now)
    return datetime.combine(closed_day, A_SHARE_CLOSE_BUFFER, tzinfo=SHANGHAI)


def a_share_market_phase(now: datetime | str | None = None) -> dict[str, Any]:
    current = shanghai_now(now)
    today = current.date()
    t = current.timetz().replace(tzinfo=None)
    is_trading = is_cn_trading_day(today)
    closed_day = latest_cn_closed_trading_day(current)
    closed_cutoff = datetime.combine(closed_day, A_SHARE_CLOSE_BUFFER, tzinfo=SHANGHAI)

    if not is_trading:
        phase = "holiday_or_weekend"
        label = "休市日（终盘数据已冻结）"
    elif t < A_SHARE_OPEN_PREP:
        phase = "pre_open"
        label = "盘前准备（上一交易日收盘已冻结）"
    elif t < A_SHARE_MIDDAY_CLOSE:
        phase = "trading_am"
        label = "上午盘中交易（短周期自动刷新）"
    elif t < time(13, 0):
        phase = "midday_break"
        label = "午间休市（复用上午收盘快照）"
    elif t < A_SHARE_CLOSE_BUFFER:
        phase = "trading_pm"
        label = "下午盘中交易（短周期自动刷新）"
    else:
        phase = "post_close"
        label = "A 股已收盘（终盘数据已冻结）"

    return {
        "phase": phase,
        "label": label,
        "is_trading_day": is_trading,
        "now": current.isoformat(timespec="seconds"),
        "latest_closed_day": closed_day.isoformat(),
        "closed_cutoff": closed_cutoff.isoformat(timespec="seconds"),
    }


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return as_aware_datetime(value, SHANGHAI).astimezone(SHANGHAI)
    try:
        return as_aware_datetime(str(value), SHANGHAI).astimezone(SHANGHAI)
    except (TypeError, ValueError):
        return None


def _parse_date(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def is_stale_reuse_reason(reason: str) -> bool:
    """Return True when a cache reuse decision is explicitly flagged as stale (must be discounted/annotated)."""
    text = str(reason or "")
    return "陈旧" in text or "stale" in text.lower()


def expected_tier2_date(kind: str, now: datetime | str | None = None) -> date:
    """Compute the expected latest disclosure date for a Tier 2 daily-release dataset."""
    current = shanghai_now(now)
    today = current.date()
    t = current.timetz().replace(tzinfo=None)
    is_trading = is_cn_trading_day(today)
    prev_day = previous_cn_trading_day(today)

    if kind == "pboc_omo":
        if is_trading and t >= time(9, 20):
            return today
        return latest_cn_closed_trading_day(current) if not is_trading else prev_day
    if kind == "margin":
        return prev_day if is_trading else latest_cn_closed_trading_day(current)
    if kind == "bonds":
        if is_trading and t >= time(17, 30):
            return today
        return latest_cn_closed_trading_day(current) if not is_trading else prev_day
    if kind == "etf":
        if is_trading and t >= time(18, 30):
            return today
        return latest_cn_closed_trading_day(current) if not is_trading else prev_day
    return latest_cn_closed_trading_day(current)


def validate_fresh_tier2_date(
    data_date: str | None,
    kind: str,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Validate newly fetched Tier 2 data against its expected release window.

    Prevents stale upstream responses (e.g. yesterday's OMO/bonds/margin/ETF) from
    silently scoring at full weight as if they were current.
    """
    expected = expected_tier2_date(kind, now)
    parsed = _parse_date(data_date)
    if parsed is None:
        return {
            "fresh": False,
            "stale": True,
            "expected_date": expected.isoformat(),
            "actual_date": "",
            "lag_days": None,
            "reason": f"新拉数据缺少有效日期（目标 ≥ {expected.isoformat()}）",
        }
    lag_days = (expected - parsed).days
    if parsed >= expected:
        return {
            "fresh": True,
            "stale": False,
            "expected_date": expected.isoformat(),
            "actual_date": parsed.isoformat(),
            "lag_days": 0,
            "reason": f"数据日期达标（{parsed.isoformat()}）",
        }
    return {
        "fresh": False,
        "stale": True,
        "expected_date": expected.isoformat(),
        "actual_date": parsed.isoformat(),
        "lag_days": lag_days,
        "reason": f"新拉数据滞后（实际 {parsed.isoformat()} < 目标 {expected.isoformat()}，已标陈旧并降权）",
    }


def can_reuse_tier1_a_share(
    fetched_at: datetime | str | None,
    now: datetime | str | None = None,
    *,
    refresh_mode: str = "smart",
    intraday_ttl_seconds: int = 240,
    news_only_max_age_hours: float = 24.0,
) -> tuple[bool, str]:
    """Tier 1 (A-share quotes, indices, 55-industry rotation, limit-up sentiment)."""
    mode = normalize_refresh_mode(refresh_mode)
    if mode == "force_all":
        return False, "强制全量重刷"
    fetched = _parse_timestamp(fetched_at)
    if fetched is None:
        return False, "尚无有效缓存"

    current = shanghai_now(now)
    phase_info = a_share_market_phase(current)
    phase = phase_info["phase"]
    cutoff = latest_cn_close_cutoff(current)

    if mode == "news_only":
        max_h = 72.0 if phase == "holiday_or_weekend" else news_only_max_age_hours
        age_hours = (current - fetched).total_seconds() / 3600.0
        if age_hours > max_h:
            return False, f"极速模式缓存超期（已陈旧 {age_hours:.1f}h > {int(max_h)}h 上限），强制补拉"
        if fetched < cutoff and phase in {"post_close", "holiday_or_weekend", "pre_open"}:
            return True, f"极速模式陈旧复用 stale（早于收盘线，缓存 {fetched.strftime('%m-%d %H:%M')}）"
        return True, f"极速模式复用缓存（{fetched.strftime('%m-%d %H:%M')}）"

    if phase in {"post_close", "holiday_or_weekend", "pre_open"}:
        if fetched >= cutoff:
            return True, f"已收盘复用终盘缓存（{fetched.strftime('%m-%d %H:%M')}）"
        return False, "旧缓存早于最近收盘线，需补拉终盘数据"

    if phase == "midday_break":
        midday_cutoff = datetime.combine(current.date(), A_SHARE_MIDDAY_CLOSE, tzinfo=SHANGHAI)
        if fetched >= midday_cutoff:
            return True, f"午休复用上午快照（{fetched.strftime('%H:%M')}）"
        return False, "旧缓存早于上午收盘，补拉午间快照"

    age = (current - fetched).total_seconds()
    if 0 <= age < intraday_ttl_seconds:
        return True, f"盘中复用 {int(age)} 秒内快照"
    return False, f"盘中缓存已超过 {int(intraday_ttl_seconds)} 秒，重新拉取"


def can_reuse_tier2_daily_release(
    data_date: str | None,
    fetched_at: datetime | str | None,
    now: datetime | str | None = None,
    *,
    kind: str,
    refresh_mode: str = "smart",
    retry_cooldown_seconds: int = 300,
    news_only_max_lag_days: int = 3,
    news_only_max_age_hours: float = 48.0,
) -> tuple[bool, str]:
    """Tier 2 (Fixed daily release: PBOC OMO, Margin RZRQ, CN/US Bonds, ETF Flow)."""
    mode = normalize_refresh_mode(refresh_mode)
    if mode == "force_all":
        return False, "强制全量重刷"
    parsed_date = _parse_date(data_date)
    fetched = _parse_timestamp(fetched_at)
    if parsed_date is None and fetched is None:
        return False, "尚无有效缓存"

    current = shanghai_now(now)
    expected = expected_tier2_date(kind, current)

    if mode == "news_only":
        if fetched is not None:
            max_h = 72.0 if not is_cn_trading_day(current.date()) else news_only_max_age_hours
            age_h = (current - fetched).total_seconds() / 3600.0
            if age_h > max_h:
                return False, f"极速模式缓存超期（{age_h:.1f}h > {int(max_h)}h），触发重拉"
        if parsed_date is not None:
            lag = (expected - parsed_date).days
            if lag > news_only_max_lag_days:
                return False, f"极速模式数据日期过旧（{parsed_date.isoformat()} 滞后目标 {expected.isoformat()} 达 {lag} 天），触发重拉"
            if lag > 0:
                return True, f"极速模式陈旧复用 stale（数据日 {parsed_date.isoformat()} < 目标 {expected.isoformat()}）"
            return True, f"极速模式复用缓存（{parsed_date.isoformat()}）"
        return True, f"极速模式陈旧复用 stale（无数据日，抓取于 {fetched.strftime('%m-%d %H:%M') if fetched else '--'}）"

    if kind == "pboc_omo":
        if parsed_date is not None and parsed_date >= expected:
            return True, f"央行 OMO 已为最新（{parsed_date.isoformat()}），当日复用"
        return False, f"央行 OMO 尚未更新至 {expected.isoformat()}，尝试拉取"

    if kind == "margin":
        if parsed_date is not None and parsed_date >= expected:
            return True, f"两融余额已为最新披露日（{parsed_date.isoformat()}），直接复用"
        if fetched is not None and 0 <= (current - fetched).total_seconds() < retry_cooldown_seconds:
            return True, f"两融暂未披露新一日数据（陈旧 stale），{int(retry_cooldown_seconds // 60)} 分钟内避免重复请求"
        return False, f"检查两融最新披露（目标 ≥ {expected.isoformat()}）"

    if kind == "bonds":
        if parsed_date is not None and parsed_date >= expected:
            return True, f"国债收益率已为最新（{parsed_date.isoformat()}），直接复用"
        if fetched is not None and 0 <= (current - fetched).total_seconds() < retry_cooldown_seconds:
            return True, f"国债尚未更新至 {expected.isoformat()}（陈旧 stale），短冷却复用"
        return False, f"拉取最新国债收益率（目标 ≥ {expected.isoformat()}）"

    if kind == "etf":
        if parsed_date is not None and parsed_date >= expected:
            return True, f"ETF 申赎已同步至 {parsed_date.isoformat()}，直接复用"
        if fetched is not None and 0 <= (current - fetched).total_seconds() < retry_cooldown_seconds:
            return True, f"ETF 尚未落盘 {expected.isoformat()}（陈旧 stale），短冷却复用"
        return False, f"检查 ETF 最新份额同步（目标 ≥ {expected.isoformat()}）"

    # Generic daily fallback
    if fetched is not None and fetched >= latest_cn_close_cutoff(current):
        return True, f"日频缓存有效（{fetched.strftime('%m-%d %H:%M')}）"
    return False, "日频缓存待更新"


def can_reuse_tier3_overseas(
    fetched_at: datetime | str | None,
    now: datetime | str | None = None,
    *,
    continuous: bool = False,
    refresh_mode: str = "smart",
    ttl_seconds: int = 900,
    news_only_max_age_hours: float = 48.0,
) -> tuple[bool, str]:
    """Tier 3 (US/Global market close batches & continuous FX/VIX anchors)."""
    mode = normalize_refresh_mode(refresh_mode)
    if mode == "force_all":
        return False, "强制全量重刷"
    fetched = _parse_timestamp(fetched_at)
    if fetched is None:
        return False, "尚无有效缓存"

    current = shanghai_now(now)
    us_close = overseas_window_start(current)
    current_ny = current.astimezone(NEW_YORK)
    wd = current_ny.weekday()
    ny_t = current_ny.timetz().replace(tzinfo=None)
    ny_weekend_closed = (wd == 4 and ny_t >= time(17, 0)) or wd == 5 or (wd == 6 and ny_t < time(18, 0))

    if mode == "news_only":
        max_h = 72.0 if ny_weekend_closed else news_only_max_age_hours
        age_h = (current - fetched).total_seconds() / 3600.0
        if age_h > max_h:
            return False, f"极速模式海外缓存超期（{age_h:.1f}h > {int(max_h)}h），强制补拉"
        if fetched < us_close:
            return True, f"极速模式陈旧复用海外缓存 stale（早于最近美股收盘，{fetched.strftime('%m-%d %H:%M')}）"
        return True, f"极速模式复用海外缓存（{fetched.strftime('%m-%d %H:%M')}）"

    if not continuous:
        if fetched >= us_close:
            return True, f"美股收盘窗口内复用（{fetched.strftime('%m-%d %H:%M')}）"
        return False, "美股已产生新收盘窗口，需刷新海外映射"

    if ny_weekend_closed and fetched >= us_close:
        return True, f"海外周末休市复用收盘锚（{fetched.strftime('%m-%d %H:%M')}）"

    age = (current - fetched).total_seconds()
    if 0 <= age < ttl_seconds:
        return True, f"海外定价锚复用 {int(age // 60)} 分钟内快照"
    return False, "海外定价锚超过刷新周期，重新拉取"


def can_reuse_tier4_low_freq(
    fetched_at: datetime | str | None,
    now: datetime | str | None = None,
    *,
    refresh_mode: str = "smart",
    max_age_hours: float = 24.0,
    news_only_max_age_hours: float = 72.0,
    invalidated_by_announcement: bool = False,
) -> tuple[bool, str]:
    """Tier 4 (Financial statements, F10, company profile, 90d reports)."""
    mode = normalize_refresh_mode(refresh_mode)
    if mode == "force_all":
        return False, "强制全量重刷"
    if invalidated_by_announcement:
        return False, "检测到最新定期报告/业绩公告，触发财报缓存失效重拉"
    fetched = _parse_timestamp(fetched_at)
    if fetched is None:
        return False, "尚无有效缓存"
    current = shanghai_now(now)
    age_hours = (current - fetched).total_seconds() / 3600.0
    if mode == "news_only":
        if age_hours > news_only_max_age_hours:
            return False, f"极速模式基本面缓存超期（{age_hours:.1f}h > {int(news_only_max_age_hours)}h），触发刷新"
        if age_hours >= max_age_hours:
            return True, f"极速模式陈旧复用基本面缓存 stale（已过 {age_hours:.1f}h，{fetched.strftime('%m-%d %H:%M')}）"
        return True, f"极速模式复用基本面缓存（{fetched.strftime('%m-%d %H:%M')}）"
    if 0 <= age_hours < max_age_hours:
        return True, f"低频资料 {age_hours:.1f} 小时内有效，直接复用"
    return False, f"低频资料超过 {int(max_age_hours)} 小时，刷新校验"


def industry_window_start(now: datetime | str | None = None) -> datetime:
    current = shanghai_now(now)
    return current.replace(hour=0, minute=0, second=0, microsecond=0)


def overseas_window_start(now: datetime | str | None = None) -> datetime:
    current_ny = as_aware_datetime(now, SHANGHAI).astimezone(NEW_YORK)
    day = current_ny.date()
    while True:
        close = datetime.combine(day, time(16, 0), tzinfo=NEW_YORK)
        if is_us_trading_day(day) and close <= current_ny:
            return close.astimezone(SHANGHAI).replace(microsecond=0)
        day -= timedelta(days=1)


def window_start(job_type: str, now: datetime | str | None = None) -> datetime:
    if job_type in {"indexes", "industry", "geopolitics"}:
        return industry_window_start(now)
    if job_type == "overseas":
        return overseas_window_start(now)
    raise ValueError("任务类型仅支持 indexes、industry、overseas 或 geopolitics")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def batch_payload(path: Path) -> dict[str, Any]:
    return _read_json(path)


def batch_fetched_at(path: Path, payload: dict[str, Any] | None = None) -> datetime | None:
    payload = payload if payload is not None else batch_payload(path)
    parsed = _parse_timestamp(payload.get("fetched_at"))
    if parsed:
        return parsed
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=SHANGHAI)
    except OSError:
        return None


def batch_file_reusable(
    path: Path,
    job_type: str,
    now: datetime | str | None = None,
    *,
    refresh_mode: str = "smart",
    news_debounce_seconds: int = 60,
    intraday_ttl_seconds: int = 240,
) -> tuple[bool, str]:
    """Tier-aware reuse check for raw Eastmoney batch files (supports post-close freeze & live news)."""
    mode = normalize_refresh_mode(refresh_mode)
    if mode == "force_all":
        return False, "强制全量重刷"
    if not path.exists():
        return False, "本地无缓存批次"
    payload = batch_payload(path)
    if not payload.get("response"):
        return False, "缓存批次数据为空（上次失败，触发断点补拉）"
    fetched_at = batch_fetched_at(path, payload)
    if not fetched_at:
        return False, "缓存缺少时间戳"

    if job_type == "geopolitics":
        # Tier 0: real-time news — always refresh per run (except brief double-click debounce)
        age = (shanghai_now(now) - fetched_at).total_seconds()
        if 0 <= age < news_debounce_seconds:
            return True, f"国际新闻 {int(age)} 秒防抖复用"
        return False, "实时新闻每次推演必重拉"

    if job_type in {"indexes", "industry"}:
        return can_reuse_tier1_a_share(
            fetched_at,
            now,
            refresh_mode=mode,
            intraday_ttl_seconds=intraday_ttl_seconds,
        )

    if job_type == "overseas":
        return can_reuse_tier3_overseas(fetched_at, now, continuous=False, refresh_mode=mode)

    return False, f"未知批次类型：{job_type}"


def batch_file_is_current(path: Path, job_type: str, now: datetime | str | None = None) -> bool:
    payload = batch_payload(path)
    if not payload.get("response"):
        return False
    fetched_at = batch_fetched_at(path, payload)
    if not fetched_at:
        return False
    current = shanghai_now(now)
    # Prevent post-close reuse of stale intraday snapshots for A-share market batches
    if job_type in {"indexes", "industry"}:
        phase = a_share_market_phase(current)["phase"]
        if phase == "post_close":
            return fetched_at.astimezone(SHANGHAI) >= latest_cn_close_cutoff(current)
    return fetched_at.astimezone(SHANGHAI) >= window_start(job_type, current)


def batch_status(project_root: Path, job_type: str, total_batches: int, now: datetime | str | None = None) -> dict[str, Any]:
    current = shanghai_now(now)
    start = window_start(job_type, current)
    folder = project_root / "data_cache" / "raw" / RAW_FOLDERS[job_type]
    completed = stale = missing = 0
    batches: list[dict[str, Any]] = []
    for batch in range(total_batches):
        path = folder / f"batch_{batch:02d}.json"
        if not path.exists():
            missing += 1
            batches.append({"batch": batch, "status": "missing"})
            continue
        payload = batch_payload(path)
        fetched_at = batch_fetched_at(path, payload)
        current_ok = bool(payload.get("response")) and fetched_at is not None and fetched_at.astimezone(SHANGHAI) >= start
        if current_ok and job_type in {"indexes", "industry"} and a_share_market_phase(current)["phase"] == "post_close":
            current_ok = fetched_at.astimezone(SHANGHAI) >= latest_cn_close_cutoff(current)
        if current_ok:
            completed += 1
            status = "current"
        else:
            stale += 1
            status = "stale"
        batches.append({
            "batch": batch,
            "status": status,
            "fetched_at": fetched_at.astimezone(SHANGHAI).isoformat(timespec="seconds") if fetched_at else "",
        })
    return {
        "completed": completed,
        "total": total_batches,
        "stale": stale,
        "missing": missing,
        "window_start": start.isoformat(timespec="seconds"),
        "batches": batches,
    }


def processed_file_is_current(payload: dict[str, Any], job_type: str, now: datetime | str | None = None) -> bool:
    source_window = _parse_timestamp(payload.get("source_window_start"))
    if not source_window:
        return False
    expected = window_start(job_type, now)
    if source_window.astimezone(UTC) != expected.astimezone(UTC):
        return False
    return int(payload.get("fresh_batch_count") or 0) > 0


def latest_current_processed(
    folder: Path,
    pattern: str,
    job_type: str,
    now: datetime | str | None = None,
) -> tuple[dict[str, Any], Path | None]:
    candidates = sorted(folder.glob(pattern), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in candidates:
        payload = _read_json(path)
        if processed_file_is_current(payload, job_type, now):
            return payload, path
    return {}, None
