from __future__ import annotations

import re
from pathlib import Path

import pytest

from advisor.web.fundamental_skill import FundamentalSkillRuntime


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = PROJECT_ROOT / "skills" / "enterprise-fundamental-research-skill"

REFERENCE_FILES = [
    "00-行业研究范式选择器.md",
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
]

INDUSTRY_FILES = [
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
]

MODEL_FILES = [
    "FCFF_DCF_Template.md",
    "Valuation_Sensitivity_Template.md",
    "Financial_Quality_Checklist.md",
]

DATA_CONNECTOR_FILES = [
    "A股数据源-a-stock-data.md",
    "港美股数据源-global-stock-data.md",
    "数据源优先级与核验规则.md",
]


def required_markdown_files() -> list[Path]:
    return [SKILL_ROOT / "SKILL.md"] + [
        *(SKILL_ROOT / "references" / name for name in REFERENCE_FILES),
        *(SKILL_ROOT / "industry_frameworks" / name for name in INDUSTRY_FILES),
        *(SKILL_ROOT / "models" / name for name in MODEL_FILES),
        *(SKILL_ROOT / "data_connectors" / name for name in DATA_CONNECTOR_FILES),
    ]


def test_skill_contains_every_required_resource():
    missing = [str(path.relative_to(SKILL_ROOT)) for path in required_markdown_files() if not path.is_file()]
    missing.extend(
        str(path.relative_to(SKILL_ROOT))
        for path in [
            SKILL_ROOT / "agents" / "openai.yaml",
            SKILL_ROOT / "outputs" / "reports" / ".gitkeep",
            SKILL_ROOT / "outputs" / "models" / ".gitkeep",
            SKILL_ROOT / "outputs" / "source_logs" / ".gitkeep",
        ]
        if not path.is_file()
    )
    assert not missing, f"缺少 Skill 文件：{missing}"


def test_skill_markdown_files_are_substantive_and_have_no_placeholders():
    empty_or_thin: list[str] = []
    placeholders: list[str] = []
    for path in required_markdown_files():
        text = path.read_text(encoding="utf-8")
        if len(text.strip()) < 500:
            empty_or_thin.append(str(path.relative_to(SKILL_ROOT)))
        if re.search(r"\b(?:TBD|TODO)\b|待补充|待填写|此处填写", text, re.IGNORECASE):
            placeholders.append(str(path.relative_to(SKILL_ROOT)))
    assert not empty_or_thin, f"内容不足：{empty_or_thin}"
    assert not placeholders, f"存在占位内容：{placeholders}"


def test_skill_frontmatter_and_interface_metadata_are_valid():
    skill_text = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert skill_text.startswith("---\n")
    assert "name: enterprise-fundamental-research-skill" in skill_text
    assert re.search(r"^description: Use when ", skill_text, re.MULTILINE)
    assert "# 企业基本面研究与估值 Skill" in skill_text

    metadata = (SKILL_ROOT / "agents" / "openai.yaml").read_text(encoding="utf-8")
    assert 'display_name: "企业基本面研究与估值"' in metadata
    assert "$enterprise-fundamental-research-skill" in metadata


def test_every_industry_framework_has_the_required_eleven_sections():
    headings = [
        "行业核心矛盾",
        "收入驱动因素",
        "利润驱动因素",
        "现金流驱动因素",
        "估值方法",
        "关键财务指标",
        "领先跟踪指标",
        "常见研究陷阱",
        "适用的 DCF 假设",
        "证伪指标",
        "输出模板",
    ]
    defects: list[str] = []
    for name in INDUSTRY_FILES:
        text = (SKILL_ROOT / "industry_frameworks" / name).read_text(encoding="utf-8")
        for index, heading in enumerate(headings, 1):
            if f"## {index}. {heading}" not in text:
                defects.append(f"{name}: {index}. {heading}")
    assert not defects, f"行业范式章节缺失：{defects}"


def test_model_templates_contain_required_fields_and_sensitivity_axes():
    dcf = (SKILL_ROOT / "models" / "FCFF_DCF_Template.md").read_text(encoding="utf-8")
    for field in [
        "Revenue", "Revenue Growth", "EBIT Margin", "EBIT", "Tax Rate", "NOPAT", "D&A",
        "Capex", "NWC", "ΔNWC", "FCFF", "Discount Factor", "PV of FCFF", "Terminal Value",
        "Enterprise Value", "Net Debt", "Equity Value", "Diluted Shares", "Per Share Value",
    ]:
        assert field in dcf

    sensitivity = (SKILL_ROOT / "models" / "Valuation_Sensitivity_Template.md").read_text(encoding="utf-8")
    for axis in ["WACC", "永续增长率", "收入 CAGR", "EBIT Margin", "Capex / Revenue", "NWC / Revenue", "估值倍数"]:
        assert axis in sensitivity

    quality = (SKILL_ROOT / "models" / "Financial_Quality_Checklist.md").read_text(encoding="utf-8")
    for section in ["利润表检查", "资产负债表检查", "现金流量表检查", "营运资本检查", "资本开支检查", "负债检查", "ROE/ROIC 检查", "异常财务信号", "数据缺口"]:
        assert section in quality


def test_master_skill_mentions_every_internal_resource():
    skill_text = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    missing = [
        relative
        for relative in [
            *(f"references/{name}" for name in REFERENCE_FILES),
            *(f"industry_frameworks/{name}" for name in INDUSTRY_FILES),
            *(f"models/{name}" for name in MODEL_FILES),
            *(f"data_connectors/{name}" for name in DATA_CONNECTOR_FILES),
        ]
        if relative not in skill_text
    ]
    assert not missing, f"SKILL.md 未声明资源：{missing}"


def test_data_connector_layer_enforces_a_stock_data_boundaries_and_provenance():
    master = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    a_share = (SKILL_ROOT / "data_connectors" / "A股数据源-a-stock-data.md").read_text(encoding="utf-8")
    priority = (SKILL_ROOT / "data_connectors" / "数据源优先级与核验规则.md").read_text(encoding="utf-8")
    combined = "\n".join((master, a_share, priority))

    for phrase in [
        "simonlin1212/a-stock-data",
        "不替代基本面研究判断",
        "未完成一级来源核验",
        "公司公告",
        "交易所公告",
        "以一级来源为准",
        "数据缺口",
        "历史财务数据优先使用公司披露文件或可靠金融数据库",
    ]:
        assert phrase in combined
    for data_type in ["行情", "K线", "盘口", "估值指标", "研报", "资金流", "龙虎榜", "热点题材", "新闻", "财务报表", "公告"]:
        assert data_type in a_share
    for metadata_field in ["数据类型", "原始数据源", "获取时间", "数据截止日", "是否经过二次计算", "是否经过一级来源核验"]:
        assert metadata_field in combined


def test_a_share_runtime_loads_data_connector_and_priority_rules(skill_runtime):
    bundle = skill_runtime.build_bundle(
        research_mode="standard",
        stock_name="中际旭创",
        evidence_text="800G光模块",
        focus="标准研究",
    )

    assert "data_connectors/A股数据源-a-stock-data.md" in bundle.loaded_files
    assert "data_connectors/数据源优先级与核验规则.md" in bundle.loaded_files
    assert "simonlin1212/a-stock-data" in bundle.content


@pytest.fixture
def skill_runtime() -> FundamentalSkillRuntime:
    return FundamentalSkillRuntime(SKILL_ROOT)


@pytest.mark.parametrize("requested", ["unified", "auto", "quick", "standard", "deep", "dcf", "快速", "标准研究", "深度报告", "DCF建模", "自动判断", ""])
def test_all_compatible_modes_normalize_to_unified(skill_runtime, requested):
    for focus in ("盘中快速判断", "完整深度报告", "建立 FCFF DCF", ""):
        assert skill_runtime.resolve_mode(requested, focus) == "unified"


def test_unsupported_mode_still_rejected(skill_runtime):
    with pytest.raises(ValueError, match="研究模式"):
        skill_runtime.resolve_mode("unsupported", "")


@pytest.mark.parametrize("evidence", ["800G 1.6T CPO 光模块 芯片", "银行保险净息差", "仅有公司名称"])
def test_unified_bundle_has_same_rigorous_resources_for_every_company(skill_runtime, evidence):
    bundle = skill_runtime.build_bundle(
        research_mode="standard", stock_name="示例公司", evidence_text=evidence, focus="关注增长质量",
    )
    assert bundle.research_mode == "unified"
    assert bundle.primary_framework is None
    assert bundle.auxiliary_frameworks == ()
    assert skill_runtime.select_frameworks(evidence) == (None, ())
    assert not any(path.startswith("industry_frameworks/") for path in bundle.loaded_files)
    assert "references/00-行业研究范式选择器.md" not in bundle.loaded_files
    for name in REFERENCE_FILES[1:]:
        assert f"references/{name}" in bundle.loaded_files
    for name in MODEL_FILES:
        assert f"models/{name}" in bundle.loaded_files
    assert "用户问题" in bundle.content
    assert "DCF 是统一研究中的可选估值工具" in bundle.content
    assert "行业证据不足，禁止静默猜测" not in bundle.content


def test_legacy_mode_and_industry_keywords_do_not_change_loaded_resources(skill_runtime):
    bundles = [skill_runtime.build_bundle(research_mode=mode, stock_name="公司", evidence_text=evidence, focus=focus)
               for mode, evidence, focus in [("quick", "银行", "快速"), ("dcf", "光模块", "DCF"), ("unified", "", "")]]
    assert all(bundle.loaded_files == bundles[0].loaded_files for bundle in bundles)


def test_runtime_does_not_require_archival_industry_resources(skill_runtime, tmp_path):
    import shutil
    root = tmp_path / "skill"
    shutil.copytree(SKILL_ROOT, root)
    shutil.rmtree(root / "industry_frameworks")
    (root / "references" / REFERENCE_FILES[0]).unlink()
    runtime = FundamentalSkillRuntime(root)
    assert runtime.validate() == []
    assert runtime.build_bundle(research_mode="unified", stock_name="银行", evidence_text="", focus="").research_mode == "unified"


def test_active_skill_instructions_use_unified_questions_and_upload_priority():
    master = (SKILL_ROOT / "SKILL.md").read_text()
    priority = (SKILL_ROOT / "data_connectors" / "数据源优先级与核验规则.md").read_text()
    assert "用户问题是本次研究的首要目标" in master
    for text in (master, priority):
        assert "同一报告期、同一口径" in text
        assert "用户上传的原始文件优先" in text
        assert "## 模式分级" not in text
    assert "根据“快速、盘中、交易前”" not in master
    assert "### Step 5：选择行业范式" not in master


def test_runtime_reports_missing_required_skill_files(tmp_path):
    runtime = FundamentalSkillRuntime(tmp_path / "missing-skill")
    missing = runtime.validate()

    assert "SKILL.md" in missing
    with pytest.raises(ValueError, match="Skill 文件不完整"):
        runtime.build_bundle(
            research_mode="standard",
            stock_name="示例公司",
            evidence_text="",
            focus="",
        )
