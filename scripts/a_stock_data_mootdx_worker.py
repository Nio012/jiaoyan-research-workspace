#!/usr/bin/env python3
"""Read mootdx finance/F10 using the a-stock-data isolated environment."""

from __future__ import annotations

import argparse
import json
import socket
from datetime import datetime
from typing import Any

from mootdx.quotes import Quotes


TDX_SERVERS = (
    ("119.97.185.59", 7709),
    ("124.70.133.119", 7709),
    ("116.205.183.150", 7709),
    ("123.60.73.44", 7709),
    ("116.205.163.254", 7709),
    ("121.36.225.169", 7709),
    ("123.60.70.228", 7709),
    ("124.71.9.153", 7709),
)
F10_CATEGORIES = ("最新提示", "公司概况", "财务分析", "资本运作", "公司大事")


def _probe(ip: str, port: int, timeout: float = 0.7) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _client():
    for server in TDX_SERVERS:
        if _probe(*server):
            return Quotes.factory(market="std", server=server)
    raise RuntimeError("所有预设通达信服务器均不可达")


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "to_dict"):
        try:
            records = value.to_dict(orient="records")
            return records[0] if len(records) == 1 else records
        except TypeError:
            return _jsonable(value.to_dict())
    return str(value)


def fetch(code: str) -> dict[str, Any]:
    client = _client()
    finance = _jsonable(client.finance(symbol=code))
    f10: dict[str, str] = {}
    for category in F10_CATEGORIES:
        try:
            value = client.F10(symbol=code, name=category)
            text = str(value or "").strip()
            if text:
                f10[category] = text[:6000]
        except Exception as exc:
            f10[category] = f"[数据缺口] {exc}"
    data_date = ""
    if isinstance(finance, dict):
        data_date = str(finance.get("report_date") or finance.get("更新日期") or "")
    return {
        "status": "loaded",
        "finance": finance,
        "f10": f10,
        "data_date": data_date,
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--code", required=True)
    args = parser.parse_args()
    try:
        payload = fetch(args.code)
    except Exception as exc:
        payload = {"status": "error", "error": str(exc)}
    print(json.dumps(payload, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
