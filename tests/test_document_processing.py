from __future__ import annotations

from pathlib import Path

from advisor.document_processing import extract_financial_table_candidates, write_financial_table_candidates


def test_extract_financial_table_candidates_keeps_financial_rows():
    text = "\n".join([
        "营业收入 100 120 140",
        "管理层讨论：公司继续聚焦高速光模块。",
        "净利润 -10 20 30",
        "经营活动产生的现金流量净额 (5) 18 26",
        "普通段落 2025 2026",
    ])

    markdown = extract_financial_table_candidates(text)

    assert "营业收入" in markdown
    assert "净利润" in markdown
    assert "经营活动产生的现金流量净额" in markdown
    assert "管理层讨论" not in markdown
    assert "普通段落" not in markdown


def test_write_financial_table_candidates_creates_sidecar_markdown(tmp_path: Path):
    text_path = tmp_path / "annual.txt"
    text_path.write_text("标题：年报\n营业收入 100 120 140\n净利润 20 30 40\n", encoding="utf-8")

    result = write_financial_table_candidates(text_path, source_title="2025年年度报告", source_file="annual.pdf")

    assert result["status"] == "extracted"
    assert result["line_count"] == 2
    table_path = Path(result["table_path"])
    assert table_path.name == "annual.tables.md"
    assert "2025年年度报告" in table_path.read_text(encoding="utf-8")
    assert "annual.pdf" in table_path.read_text(encoding="utf-8")
