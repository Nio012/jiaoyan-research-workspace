#!/usr/bin/env python3
"""Import an external Markdown stock deep-dive report into the local SQLite database."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from advisor.web.db import ResearchDatabase
from advisor.web.stock_deep_dive import normalize_stock_code

SHANGHAI = ZoneInfo("Asia/Shanghai")


def main() -> int:
    parser = argparse.ArgumentParser(description="将本地 Markdown 个股深度研究报告导入椒盐研究工作台")
    parser.add_argument("--code", required=True, help="股票代码，如 300308、600563 或 02509.HK")
    parser.add_argument("--name", required=True, help="股票简称，如 中际旭创")
    parser.add_argument("--file", required=True, help="Markdown 报告文件路径")
    parser.add_argument("--date", default="", help="报告日期 YYYY-MM-DD（默认今日）")
    parser.add_argument("--model", default="External Import v2.0", help="来源模型或作者标记")
    args = parser.parse_args()

    md_path = Path(args.file).expanduser().resolve()
    if not md_path.is_file():
        print(f"错误：文件不存在 {md_path}", file=sys.stderr)
        return 1

    code = normalize_stock_code(args.code)
    markdown = md_path.read_text(encoding="utf-8")
    report_date = args.date or datetime.now(SHANGHAI).date().isoformat()

    db = ResearchDatabase(PROJECT_ROOT / "data_cache" / "advisor_web.sqlite3")
    saved = db.save_stock_deep_dive_report({
        "stock_code": code,
        "stock_name": args.name.strip(),
        "report_date": report_date,
        "report_markdown": markdown,
        "report_json": {
            "research_mode": "unified",
            "imported": True,
            "source_file": md_path.name,
            "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        },
        "source_list": [{"type": "imported_markdown", "file": md_path.name}],
        "model_name": args.model,
        "prompt_version": "enterprise_fundamental_research-1.0",
    })
    print(f"已导入：{args.name}（{code}）· {len(markdown)} 字 · ID={saved.get('id')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
