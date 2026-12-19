from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from advisor.analysis.final_advisor import AdvisorEngine
from advisor.analysis.prompt_policy import validate_research_prompt
from advisor.memory.decision_log import append_decision_log
from advisor.reports.json_renderer import render_json
from advisor.reports.markdown_renderer import render_markdown

ROOT = Path(__file__).resolve().parents[2]


def parse_day(value: str) -> date:
    return date.fromisoformat(value)


def generate(day: date, frequency: str) -> tuple[Path, Path]:
    missing_prompt_terms = validate_research_prompt(ROOT / "config" / "research_prompt.md")
    if missing_prompt_terms:
        raise RuntimeError(f"固定研究 Prompt 缺少强制项: {missing_prompt_terms}")
    report = AdvisorEngine(ROOT).build(day, frequency)
    folder = ROOT / "reports" / frequency
    stem = day.isoformat()
    md = render_markdown(report, folder / f"{stem}.md")
    js = render_json(report, folder / f"{stem}.json")
    append_decision_log(report, ROOT / "data_cache" / "logs" / "decision_log.csv")
    return md, js


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A股日频/周频研究顾问（不交易、不下单）")
    sub = parser.add_subparsers(dest="command", required=True)
    daily = sub.add_parser("daily"); daily.add_argument("--date", required=True)
    weekly = sub.add_parser("weekly"); weekly.add_argument("--week", required=True, help="ISO week, e.g. 2026-W26")
    update = sub.add_parser("update-data"); update.add_argument("--date", required=True)
    rank = sub.add_parser("rank-industries"); rank.add_argument("--date", required=True)
    stock = sub.add_parser("analyze-stock"); stock.add_argument("--code", required=True); stock.add_argument("--date", required=True)
    industry = sub.add_parser("analyze-industry"); industry.add_argument("--name", required=True); industry.add_argument("--date", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    engine = AdvisorEngine(ROOT)
    if args.command == "daily":
        paths = generate(parse_day(args.date), "daily")
        print(f"已生成: {paths[0]}\n已生成: {paths[1]}")
    elif args.command == "weekly":
        week_start = datetime.strptime(args.week + "-1", "%G-W%V-%u").date()
        paths = generate(week_start, "weekly")
        print(f"已生成: {paths[0]}\n已生成: {paths[1]}")
    elif args.command == "update-data":
        engine.build(parse_day(args.date))
        print("数据更新完成；不可用源已按缓存/模拟策略降级。")
    elif args.command == "rank-industries":
        result = engine.build(parse_day(args.date)).industry_ranking
        print(json.dumps([x.model_dump() for x in result], ensure_ascii=False, indent=2))
    elif args.command == "analyze-stock":
        print(json.dumps(engine.analyze_stock(args.code, parse_day(args.date)), ensure_ascii=False, indent=2))
    elif args.command == "analyze-industry":
        result = engine.analyze_industry(args.name, parse_day(args.date))
        result["score"] = result["score"].model_dump()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
