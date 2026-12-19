from __future__ import annotations

import re
from pathlib import Path
from typing import Any


FINANCIAL_KEYWORDS = (
    "营业收入",
    "收入",
    "营业成本",
    "毛利",
    "净利润",
    "归属于",
    "扣非",
    "每股收益",
    "现金流",
    "经营活动",
    "投资活动",
    "筹资活动",
    "资产总计",
    "负债合计",
    "所有者权益",
    "应收账款",
    "存货",
    "研发费用",
    "销售费用",
    "管理费用",
    "财务费用",
)

NUMBER_PATTERN = re.compile(r"(?<![\w.])-?\(?\d[\d,]*(?:\.\d+)?\)?%?")


def _has_financial_keyword(line: str) -> bool:
    return any(keyword in line for keyword in FINANCIAL_KEYWORDS)


def _number_count(line: str) -> int:
    return len(NUMBER_PATTERN.findall(line.replace("，", ",")))


def _clean_cell(value: str) -> str:
    return re.sub(r"\s+", " ", value).replace("|", "｜").strip()


def extract_financial_table_candidates(text: str, *, max_lines: int = 240) -> str:
    """Extract layout-preserving financial table candidate rows from plain text.

    This intentionally does not pretend to reconstruct the exact PDF table.
    It preserves suspicious financial rows so the model can inspect them with
    an explicit warning that these are candidates, not audited structured data.
    """
    rows: list[str] = []
    for raw_line in str(text or "").splitlines():
        line = _clean_cell(raw_line)
        if len(line) < 4:
            continue
        if _has_financial_keyword(line) and _number_count(line) >= 2:
            rows.append(line)
        if len(rows) >= max_lines:
            break
    if not rows:
        return ""
    table = [
        "| 序号 | PDF/TXT 表格候选行 |",
        "| ---: | --- |",
    ]
    table.extend(f"| {index} | {row} |" for index, row in enumerate(rows, 1))
    return "\n".join(table)


def write_financial_table_candidates(
    text_path: Path,
    *,
    source_title: str = "",
    source_file: str = "",
) -> dict[str, Any]:
    text_path = Path(text_path)
    table_path = text_path.with_suffix(".tables.md")
    if not text_path.is_file():
        return {"status": "missing", "table_path": str(table_path), "line_count": 0, "error": "文本文件不存在"}
    text = text_path.read_text(encoding="utf-8", errors="ignore")
    table = extract_financial_table_candidates(text)
    if not table:
        return {"status": "missing", "table_path": str(table_path), "line_count": 0, "error": "未发现财务表格候选行"}
    line_count = max(0, table.count("\n") - 1)
    header = "\n".join([
        "# 财务表格候选抽取",
        "",
        f"- 来源标题：{source_title or text_path.stem}",
        f"- 原始文件：{source_file or text_path.name}",
        "- 说明：以下内容来自 PDF/TXT 版式文本的启发式抽取，只作为模型核验线索；最终财务结论仍应回到公告原文和结构化财报核验。",
        "",
    ])
    table_path.write_text(header + table + "\n", encoding="utf-8")
    return {"status": "extracted", "table_path": str(table_path), "line_count": line_count, "error": ""}
