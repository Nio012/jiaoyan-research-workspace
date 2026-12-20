from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")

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


def is_us_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in US_MARKET_HOLIDAYS

RAW_FOLDERS = {
    "indexes": "eastmoney_index_batches",
    "industry": "eastmoney_rotation_batches",
    "overseas": "eastmoney_overseas_batches",
    "geopolitics": "eastmoney_geopolitical_batches",
}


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
    raise ValueError("任务类型仅支持 industry 或 overseas")


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return as_aware_datetime(str(value), SHANGHAI)
    except (TypeError, ValueError):
        return None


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


def batch_file_is_current(path: Path, job_type: str, now: datetime | str | None = None) -> bool:
    payload = batch_payload(path)
    if not payload.get("response"):
        return False
    fetched_at = batch_fetched_at(path, payload)
    if not fetched_at:
        return False
    return fetched_at.astimezone(SHANGHAI) >= window_start(job_type, now)


def batch_status(project_root: Path, job_type: str, total_batches: int, now: datetime | str | None = None) -> dict[str, Any]:
    start = window_start(job_type, now)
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
        current = bool(payload.get("response")) and fetched_at is not None and fetched_at.astimezone(SHANGHAI) >= start
        if current:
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
