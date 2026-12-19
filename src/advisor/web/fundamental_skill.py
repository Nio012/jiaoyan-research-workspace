from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


REFERENCE_FILES = (
    "01-公司概况分析-Skill.md",
    "02-财务质量分析-Skill.md",
    "03-单位经济模型分析-Skill.md",
    "04-商业模式和竞争优势分析-Skill.md",
    "05-管理层评估-Skill.md",
    "06-市场预期和分歧分析-Skill.md",
    "07-企业估值和预期回报-Skill.md",
    "08-正式报告模板与质量门槛.md",
    "09-估值单位校验与模型自检.md",
    "10-FCFF自由现金流DCF模型-Skill.md",
)

INDUSTRY_FILES = (
    "AI算力与光模块.md",
    "半导体.md",
    "消费电子.md",
    "汽车零部件.md",
    "新能源与储能.md",
    "医药.md",
    "消费.md",
    "周期资源.md",
    "软件互联网.md",
    "金融.md",
    "公用事业与高股息.md",
)

MODEL_FILES = (
    "FCFF_DCF_Template.md",
    "Valuation_Sensitivity_Template.md",
    "Financial_Quality_Checklist.md",
)

DATA_CONNECTOR_FILES = (
    "A股数据源-a-stock-data.md",
    "港美股数据源-global-stock-data.md",
    "数据源优先级与核验规则.md",
)

MODE_ALIASES = {
    "快速": "quick",
    "快速扫描": "quick",
    "标准": "standard",
    "标准研究": "standard",
    "深度": "deep",
    "深度报告": "deep",
    "建模": "dcf",
    "dcf建模": "dcf",
    "自动": "auto",
    "自动判断": "auto",
}

@dataclass(frozen=True)
class SkillBundle:
    research_mode: str
    primary_framework: str | None
    auxiliary_frameworks: tuple[str, ...]
    loaded_files: tuple[str, ...]
    content: str


class FundamentalSkillRuntime:
    def __init__(self, skill_root: Path):
        self.skill_root = Path(skill_root)

    @property
    def required_files(self) -> tuple[str, ...]:
        return (
            "SKILL.md",
            "agents/openai.yaml",
            *(f"references/{name}" for name in REFERENCE_FILES),
            *(f"models/{name}" for name in MODEL_FILES),
            *(f"data_connectors/{name}" for name in DATA_CONNECTOR_FILES),
            "outputs/reports/.gitkeep",
            "outputs/models/.gitkeep",
            "outputs/source_logs/.gitkeep",
        )

    def validate(self) -> list[str]:
        return [relative for relative in self.required_files if not (self.skill_root / relative).is_file()]

    def resolve_mode(self, requested: str, focus: str) -> str:
        value = str(requested or "auto").strip().lower()
        value = MODE_ALIASES.get(value, value)
        if value not in {"unified", "auto", "quick", "standard", "deep", "dcf"}:
            raise ValueError(f"不支持的研究模式：{requested}")
        return "unified"

    def select_frameworks(self, evidence_text: str) -> tuple[str | None, tuple[str, ...]]:
        """Compatibility API: every company now uses the same research framework."""
        return None, ()

    def _read(self, relative: str) -> str:
        return (self.skill_root / relative).read_text(encoding="utf-8")

    def build_bundle(
        self,
        *,
        research_mode: str,
        stock_name: str,
        evidence_text: str,
        focus: str,
        market: str = "a_share",
    ) -> SkillBundle:
        missing = self.validate()
        if missing:
            raise ValueError(f"Skill 文件不完整：{', '.join(missing)}")

        mode = self.resolve_mode(research_mode, focus)
        primary, auxiliary = None, ()
        market_key = str(market or "a_share").strip().lower()
        market_connector = (
            DATA_CONNECTOR_FILES[1]
            if market_key in {"hk", "hong_kong", "us", "usa", "global", "adr"}
            else DATA_CONNECTOR_FILES[0]
        )
        loaded: list[str] = [
            "SKILL.md",
            f"data_connectors/{DATA_CONNECTOR_FILES[2]}",
            f"data_connectors/{market_connector}",
        ]
        loaded.extend(f"references/{name}" for name in REFERENCE_FILES)
        loaded.extend(f"models/{name}" for name in MODEL_FILES)

        sections = [
            "# 本次 Skill 执行清单",
            f"- 研究模式：{mode}",
            "- 所有公司使用统一研究框架，按用户问题和证据组织结论。",
            "- DCF 是统一研究中的可选估值工具，仅在证据充分且方法适用时执行。",
            f"- 已加载文件：{', '.join(loaded)}",
        ]
        for relative in loaded:
            sections.extend(("", f"<!-- resource: {relative} -->", self._read(relative)))

        return SkillBundle(
            research_mode=mode,
            primary_framework=primary,
            auxiliary_frameworks=auxiliary,
            loaded_files=tuple(loaded),
            content="\n".join(sections),
        )
