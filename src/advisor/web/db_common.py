"""Shared JSON/time/row helpers for modular ResearchDatabase mixins."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def json_loads(value: Any, default: Any) -> Any:
    try:
        return json.loads(value or json_dumps(default))
    except (TypeError, json.JSONDecodeError):
        return default


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None
