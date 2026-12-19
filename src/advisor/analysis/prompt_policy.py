from pathlib import Path

REQUIRED_PROMPT_TERMS = (
    "完整行业轮换", "分批查询", "海外市场完整映射", "国际政治与政策事件",
    "美伊", "瑞士", "霍尔木兹海峡", "来源", "置信度", "数据完整性门槛",
)


def validate_research_prompt(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [term for term in REQUIRED_PROMPT_TERMS if term not in text]

