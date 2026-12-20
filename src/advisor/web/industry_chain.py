from __future__ import annotations

from advisor.web.research_sessions import snapshot_context, context_prompt, append_question_check
from advisor.web.research_evidence import EVIDENCE_RULES, verify_documents
from advisor.llm.agy_cli import is_keyless_profile

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.llm import LLMClient
from advisor.llm.prompt_renderer import PromptRenderer
from advisor.web.db import ResearchDatabase
from advisor.web.information_collection import snapshot_items_by_key, snapshot_provenance_table


SHANGHAI = ZoneInfo("Asia/Shanghai")
NODE_TEMPLATES = [
    ("upstream", "上游资源/材料"),
    ("midstream", "中游制造/集成"),
    ("downstream", "下游客户/渠道"),
    ("equipment", "设备与工艺"),
    ("material", "关键材料"),
    ("application", "终端应用"),
    ("customer", "核心客户"),
    ("risk", "风险与反证"),
]


class IndustryChainService:
    def __init__(self, project_root: Path, db: ResearchDatabase, secrets, *, client: LLMClient | None = None):
        self.root = project_root
        self.db = db
        self.secrets = secrets
        self.client = client or LLMClient()
        self.prompts = PromptRenderer(project_root / "prompts")

    def _latest_processed(self, pattern: str) -> dict[str, Any]:
        processed = self.root / "data_cache" / "processed"
        candidates = sorted(processed.glob(pattern), key=lambda path: path.stat().st_mtime, reverse=True)
        if not candidates:
            return {"status": "数据缺失"}
        try:
            payload = json.loads(candidates[0].read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"status": "数据缺失", "path": str(candidates[0])}
        payload["_path"] = str(candidates[0])
        return payload

    def _input_snapshot(self, chain_name: str, focus: str) -> dict[str, Any]:
        return {
            "chain_name": chain_name,
            "focus": focus,
            "industry_cache": self._latest_processed("eastmoney_industry_rotation_*.json"),
            "overseas_cache": self._latest_processed("eastmoney_overseas_*.json"),
            "ideas": self.db.latest_context(report_limit=0, idea_limit=20).get("ideas") or [],
        }

    @staticmethod
    def _compact_payload(value: Any, max_chars: int = 8000) -> Any:
        """Trim bloated rawTable/duplicate fields from upstream payloads so LLM context stays focused and fast."""
        def _strip(obj: Any) -> Any:
            if isinstance(obj, dict):
                out = {}
                for k, v in obj.items():
                    if k in {"rawTable", "raw", "requestId", "traceId"} and ("table" in obj or "data" in obj or "dataTableDTOList" in obj):
                        continue
                    out[k] = _strip(v)
                return out
            if isinstance(obj, list):
                return [_strip(x) for x in obj[:30]]
            if isinstance(obj, str) and len(obj) > 1200:
                return obj[:1200] + "…(已截断)"
            return obj

        cleaned = _strip(value)
        raw = json.dumps(cleaned, ensure_ascii=False)
        if len(raw) <= max_chars:
            return cleaned
        return {"truncated": True, "summary_preview": raw[:max_chars] + "…(数据过长已压缩)"}

    @staticmethod
    def _extract_free_section(item: dict[str, Any]) -> dict[str, Any]:
        payload = item.get("normalized_payload") if isinstance(item, dict) else None
        if not isinstance(payload, dict):
            return {}
        resp = payload.get("response")
        if isinstance(resp, dict):
            if resp.get("engine") == "free_market_data" and isinstance(resp.get("data"), dict):
                return resp["data"]
            if isinstance(resp.get("structured_leaders"), dict):
                return resp["structured_leaders"]
        return {}

    @classmethod
    def _build_structured_fact_sheet(cls, items: dict[str, dict[str, Any]], chain_name: str) -> str:
        """Render dense, citation-ready structured Markdown tables from sealed snapshot items."""
        lines: list[str] = [f"### 结构化硬数据事实表（{chain_name}）"]

        def fmt(val: Any, suffix: str = "") -> str:
            if val in (None, "", "-"):
                return "--"
            if isinstance(val, float):
                return f"{val:.2f}{suffix}"
            return f"{val}{suffix}"

        # 1. Market & Board Overview
        mkt = cls._extract_free_section(items.get("industry.market") or {})
        if mkt:
            pb = mkt.get("primary_board") or {}
            if pb:
                lines.append(
                    f"- **匹配核心板块**：{pb.get('name')}（`{pb.get('code')}`）｜最新涨跌幅：{fmt(pb.get('change_pct'), '%')}｜"
                    f"成交额：{fmt(pb.get('amount_yi'), '亿')}｜主力净流入：{fmt(pb.get('main_net_inflow_yi'), '亿')}｜"
                    f"涨跌家数：{pb.get('up_count', '--')}/{pb.get('down_count', '--')}｜领涨股：{pb.get('leader_name') or '--'}"
                )
            lines.append(
                f"- **龙头样本聚合**：覆盖 {mkt.get('leader_count', 0)} 家 A 股核心公司｜合计总市值：{fmt(mkt.get('leaders_total_mcap_yi'), '亿')}｜"
                f"PE-TTM 中位数：{fmt(mkt.get('leaders_median_pe_ttm'), 'x')}｜龙头当日均涨跌：{fmt(mkt.get('leaders_avg_change_pct'), '%')}"
            )

        # 2. A-share Leaders Valuation & Financial Table
        cons = cls._extract_free_section(items.get("industry.constituents") or {})
        companies = cons.get("companies") or []
        if companies:
            lines.extend([
                "",
                "#### A股核心产业链公司实时估值与财务表（东方财富零积分实时快照）",
                "| 代码 | 名称 | 最新价(元) | 涨跌幅 | 总市值(亿) | PE-TTM | PB | 营收(亿)/同比 | 归母净利(亿)/同比 | 毛利率 | 净利率 | ROE | 主力净流入(亿) |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ])
            for c in companies[:10]:
                rev_str = f"{fmt(c.get('revenue_yi'))} / {fmt(c.get('revenue_yoy_pct'), '%')}"
                np_str = f"{fmt(c.get('net_profit_yi'))} / {fmt(c.get('net_profit_yoy_pct'), '%')}"
                lines.append(
                    f"| {c.get('code')} | {c.get('name')} | {fmt(c.get('last_price'))} | {fmt(c.get('change_pct'), '%')} | "
                    f"{fmt(c.get('market_cap_yi'))} | {fmt(c.get('pe_ttm'))} | {fmt(c.get('pb'))} | {rev_str} | {np_str} | "
                    f"{fmt(c.get('gross_margin_pct'), '%')} | {fmt(c.get('net_margin_pct'), '%')} | {fmt(c.get('roe_pct'), '%')} | "
                    f"{fmt(c.get('main_net_inflow_yi'))} |"
                )

        # 2b. Top 5 Leaders 3-Year Annual + 4-Period Financial Trend & Profit Cycle Diagnosis
        trends = cons.get("financial_trends") or []
        if trends:
            lines.extend([
                "",
                "#### 核心龙头近3年及近4期财务趋势与盈利周期诊断（东方财富 F10 零积分）",
                "| 公司 | 近3年营收轨迹(亿) | 近3年毛利率轨迹 | 近4期最新毛利率 | 净现比(现金流质量) | 量化周期判定 |",
                "| --- | --- | --- | --- | --- | --- |",
            ])
            for tr in trends[:5]:
                ann = tr.get("annual_3y") or []
                qtr = tr.get("recent_4_periods") or []
                diag = tr.get("diagnosis") or {}
                ann_rev = " → ".join(
                    f"{a.get('period','').replace('年报','')}:{fmt(a.get('revenue_yi'))}"
                    for a in reversed(ann)
                ) or "--"
                ann_gm = " → ".join(
                    f"{a.get('period','').replace('年报','')}:{fmt(a.get('gross_margin_pct'), '%')}"
                    for a in reversed(ann)
                ) or "--"
                qtr_gm = " → ".join(
                    f"{q.get('period','')}:{fmt(q.get('gross_margin_pct'), '%')}"
                    for q in reversed(qtr[:3])
                ) or "--"
                lines.append(
                    f"| {tr.get('name')}({tr.get('code')}) | {ann_rev} | {ann_gm} | {qtr_gm} | "
                    f"{diag.get('cash_quality') or '--'} | **{diag.get('cycle_stage') or '--'}**（{diag.get('margin_trend') or '--'}） |"
                )

        # 3. Overseas Peers Mapping
        ovs = cls._extract_free_section(items.get("industry.overseas_mapping") or {})
        ovs_items = ovs.get("items") or []
        if ovs_items:
            lines.extend([
                "",
                "#### 海外产业链对标与全球基准（东方财富全球行情直连）",
                "| 标的 | 代码 | 最新日期 | 收盘价 | 1日涨跌 | 近20日涨跌 |",
                "| --- | --- | --- | --- | --- | --- |",
            ])
            for o in ovs_items[:8]:
                d0 = (o.get("dates") or [""])[0]
                c0 = (o.get("closes") or ["--"])[0]
                lines.append(
                    f"| {o.get('entity')} | {o.get('symbol')} | {d0} | {c0} | {fmt(o.get('change_1d_pct'), '%')} | {fmt(o.get('change_20d_pct'), '%')} |"
                )

        # 4. Recent 90d Brokerage Reports + Full-Text Deep-Dive Excerpts
        reps = cls._extract_free_section(items.get("industry.reports") or {})
        rep_items = reps.get("items") or []
        fulltext_reps = [r for r in rep_items if r.get("fulltext_excerpt")]
        if rep_items:
            lines.extend([
                "",
                f"#### 近90天券商行业与龙头研报摘要（共 {len(rep_items)} 篇，已自动精读正文 {len(fulltext_reps)} 篇）",
            ])
            for r in rep_items[:15]:
                pred = ""
                if r.get("eps_this_year") or r.get("pe_this_year"):
                    pred = f"｜当年预测EPS={r.get('eps_this_year') or '--'}/PE={r.get('pe_this_year') or '--'}，明年EPS={r.get('eps_next_year') or '--'}/PE={r.get('pe_next_year') or '--'}"
                target = r.get("stock_name") or r.get("industry_name") or chain_name
                lines.append(
                    f"- [{r.get('date')}] {r.get('org')}｜{target}（{r.get('rating') or r.get('kind')}）：《{r.get('title')}》{pred}"
                )
        if fulltext_reps:
            lines.extend([
                "",
                "#### Top 券商研报正文核心摘录（自动精读提取）",
            ])
            for r in fulltext_reps[:4]:
                pdf_note = f"｜PDF原件：{r.get('pdf_url')}" if r.get("pdf_url") else ""
                lines.append(f"- **[{r.get('date')}] {r.get('org')}《{r.get('title')}》**{pdf_note}")
                lines.append(f"  > {str(r.get('fulltext_excerpt') or '')[:850]}")

        # 5. Recent 30d Real-Time Industry News & Policy
        news = cls._extract_free_section(items.get("industry.news_and_policy") or {})
        news_items = news.get("items") or []
        if news_items:
            lines.extend([
                "",
                "#### 近30天产业链实时新闻与政策事件（Tier 0 实时检索）",
            ])
            for n in news_items[:15]:
                summary = str(n.get("summary") or "").strip()
                snippet = f" — {summary[:140]}" if summary else ""
                lines.append(f"- [{n.get('published_at')}] ({n.get('source')}) {n.get('title')}{snippet}")

        # 5b. Pass 2 Agentic Gap-Driven Enrichment Audit & Targeted Evidence
        gap_enr = news.get("gap_enrichment") or {}
        dim_cov = gap_enr.get("dimension_coverage") or {}
        p2_ev = gap_enr.get("pass2_evidence") or {}
        if dim_cov:
            lines.extend([
                "",
                "#### 二阶段缺口检测与定向补搜闭环（Pass 2 Agentic Enrichment）",
                "| 投研核心维度 | 一轮命中 | 二轮定向补搜新增 | 状态 |",
                "| --- | --- | --- | --- |",
            ])
            for _dk, info in dim_cov.items():
                tot = int(info.get("pass1_hits") or 0) + int(info.get("pass2_added") or 0)
                st = "已充分覆盖" if tot >= 2 else "公开资料偏薄（需年报/调研核实）"
                lines.append(
                    f"| {info.get('label')} | {info.get('pass1_hits', 0)} 条 | +{info.get('pass2_added', 0)} 条 | {st} |"
                )
        if p2_ev:
            lines.append("- **Pass 2 缺口定向补搜高密度证据**：")
            for dk, ev_rows in p2_ev.items():
                dlabel = (dim_cov.get(dk) or {}).get("label") or dk
                for ev in ev_rows[:3]:
                    lines.append(
                        f"  - [{dlabel}｜{ev.get('published_at','')}] ({ev.get('source','')}) {ev.get('title','')} — {str(ev.get('summary') or '')[:140]}"
                    )

        # 5.5 Industry Quarterly Prosperity & Inventory Cycle Dashboard (Stage 3)
        cons_sec = cls._extract_free_section(items.get("industry.constituents") or {})
        q_pros = cons_sec.get("quarterly_prosperity") if isinstance(cons_sec, dict) else None
        if isinstance(q_pros, dict) and q_pros.get("available") and q_pros.get("quarters"):
            lines.extend([
                "",
                f"#### 产业链季度财报景气与库存周期聚合（样本 {len(q_pros.get('sample_companies') or [])} 家核心公司 · 判定：{q_pros.get('cycle_stage') or '待定'}）",
                "| 报告期 | 样本数 | 营收同比中位 | 净利同比中位 | 毛利率中位 | ROE中位 | 存货同比中位 | 净现比中位 |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ])
            for q in q_pros["quarters"]:
                def _fp(v):
                    return f"{float(v):+.2f}%" if isinstance(v, (int, float)) else "--"
                def _fv(v, suf="%"):
                    return f"{float(v):.2f}{suf}" if isinstance(v, (int, float)) else "--"
                lines.append(
                    f"| {q.get('report_date','')} | {q.get('sample_count',0)} | {_fp(q.get('revenue_yoy_median_pct'))} "
                    f"| {_fp(q.get('profit_yoy_median_pct'))} | {_fv(q.get('gross_margin_median_pct'))} "
                    f"| {_fv(q.get('roe_median_pct'))} | {_fp(q.get('inventory_yoy_median_pct'))} "
                    f"| {_fv(q.get('ocf_to_profit_median'), 'x')} |"
                )

        # 6. Explicit Data Availability & Source Provenance Audit (honest verification tiering)
        loaded_fields = []
        backfilled_names = [f"{c.get('name')}({c.get('code')})" for c in companies if c.get("backfilled")]
        if companies:
            loaded_fields.append(f"A股{len(companies)}家龙头股价/总市值/PE-TTM/PB/财务快照（东方财富/腾讯三方行情接口，未经公告原件逐项复核）")
        if trends:
            loaded_fields.append(f"前{len(trends)}家核心龙头近3年+近4期毛利率/净现比趋势（东方财富F10汇总，供参考）")
        if ovs_items:
            loaded_fields.append(f"海外{len(ovs_items)}项对标收盘价与涨跌幅（公开行情直连）")
        if rep_items:
            loaded_fields.append(f"近90天{len(rep_items)}篇券商研报（含{len(fulltext_reps)}篇正文核心精读，属卖方观点/预测）")
        if news_items:
            loaded_fields.append(f"近30天{len(news_items)}条实时产业新闻（公开资讯）")
        if gap_enr.get("pass2_added_count"):
            loaded_fields.append(f"Pass 2 定向补搜新增{gap_enr['pass2_added_count']}条公开资讯")
        rem_gaps = gap_enr.get("remaining_gaps") or []
        lines.extend([
            "",
            "#### 数据完整度与可信度分级约束",
            f"- **已采集公开接口/三方数据**：{'；'.join(loaded_fields) if loaded_fields else '见下方原始快照'}。",
            *(
                [f"- **Pass 2 三重校验补全标的**：{'、'.join(backfilled_names)}（经代码+名称+赛道文共现校验纳入，须在报告中注明为二阶段补全并复核主营业务占比）。"]
                if backfilled_names else []
            ),
            f"- **经二轮补搜仍偏薄的公开维度**：{'、'.join(rem_gaps) if rem_gaps else '核心维度均已完成多源覆盖'}。",
            "- **强制写作纪律**：凡上述表格、研报正文摘录、历史财务趋势与二轮补搜证据中已提供的数据，必须直接引用并如实标注**来源通道、实际数据日期与可信度等级（公开行情/三方F10/卖方研报/公开资讯，不得夸大为“一级公告原件核验”）**，严禁把已有数字误写为“不确定”；仅对未公开披露的细颗粒度运营口径（如保密客户单价、单厂月度良率/排产）标明“未公开披露（需年报/纪要核实）”。",
        ])
        return "\n".join(lines)

    def _input_from_sealed_snapshot(self, snapshot: dict[str, Any], chain_name: str, focus: str) -> dict[str, Any]:
        items = snapshot_items_by_key(snapshot)

        def payload(key: str, limit: int = 7000) -> Any:
            item = items.get(key) or {}
            value = item.get("normalized_payload")
            if not isinstance(value, dict):
                return {}
            return self._compact_payload(value, max_chars=limit)

        fact_sheet = self._build_structured_fact_sheet(items, chain_name)
        mkt_free = self._extract_free_section(items.get("industry.market") or {})
        cons_free = self._extract_free_section(items.get("industry.constituents") or {})
        reps_free = self._extract_free_section(items.get("industry.reports") or {})
        news_free = self._extract_free_section(items.get("industry.news_and_policy") or {})
        ovs_free = self._extract_free_section(items.get("industry.overseas_mapping") or {})
        gap_enr = news_free.get("gap_enrichment") or {}

        return {
            "snapshot_id": snapshot["id"],
            "chain_name": chain_name,
            "focus": focus,
            "structured_fact_sheet": fact_sheet,
            "industry_cache": payload("industry.market", 3500),
            "overseas_cache": payload("industry.overseas_mapping", 3000),
            "constituents": payload("industry.constituents", 4500),
            "reports": payload("industry.reports", 4000),
            "news_and_policy": payload("industry.news_and_policy", 4000),
            "_summary_meta": {
                "leader_count": mkt_free.get("leader_count") or len(cons_free.get("companies") or []),
                "trend_count": len(cons_free.get("financial_trends") or []),
                "fulltext_report_count": sum(1 for r in (reps_free.get("items") or []) if r.get("fulltext_excerpt")),
                "pass2_added_count": int(gap_enr.get("pass2_added_count") or 0),
                "primary_board": (mkt_free.get("primary_board") or {}).get("name") or "",
                "overseas_count": len(ovs_free.get("items") or []),
                "data_as_of": (items.get("industry.market") or {}).get("data_cutoff") or "",
            },
            "data_gaps": snapshot.get("data_gaps") or [],
            "ideas": self.db.latest_context(report_limit=0, idea_limit=20).get("ideas") or [],
        }

    def generate_from_snapshot(self, data: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
        return self.generate({**data, "_sealed_snapshot": snapshot})

    @staticmethod
    def _premise_table(snapshot: dict[str, Any], generated: datetime) -> str:
        industry = snapshot.get("industry_cache") or {}
        overseas = snapshot.get("overseas_cache") or {}
        meta = snapshot.get("_summary_meta") or {}
        if meta.get("leader_count") or meta.get("primary_board"):
            ind_state = (
                f"已匹配板块「{meta.get('primary_board') or '多龙头聚合'}」· {meta.get('leader_count', 0)} 家核心公司"
                + (f"（近3年财务趋势 {meta.get('trend_count', 0)} 家）" if meta.get("trend_count") else "")
            )
            ind_date = meta.get("data_as_of") or industry.get("data_as_of") or generated.date().isoformat()
        else:
            ind_state = f"覆盖率 {float(industry.get('coverage') or 0):.1%}"
            ind_date = industry.get("data_as_of") or industry.get("date") or industry.get("status") or "未标注"
        if meta.get("overseas_count"):
            ovs_state = f"已覆盖 {meta.get('overseas_count')} 项海外产业链对标"
            ovs_date = meta.get("data_as_of") or overseas.get("data_as_of") or generated.date().isoformat()
        else:
            ovs_state = f"覆盖率 {float(overseas.get('coverage') or 0):.1%}"
            ovs_date = overseas.get("date") or overseas.get("status") or "未标注"
        enr_state = (
            f"自动精读券商研报 {meta.get('fulltext_report_count', 0)} 篇 · Pass 2 缺口定向补搜 +{meta.get('pass2_added_count', 0)} 条"
            if (meta.get("fulltext_report_count") or meta.get("pass2_added_count"))
            else "常规单轮研报与实时新闻快照"
        )
        return "\n".join([
            "## 分析前提",
            "",
            "| 分析条件 | 当前状态 | 数据日期/截止时间 | 对结论的影响 |",
            "| --- | --- | --- | --- |",
            f"| 行业板块与龙头财务 | {ind_state} | {ind_date} | 支撑产业链格局、估值与盈利周期穿透 |",
            f"| 研报精读与缺口补搜 | {enr_state} | {ind_date} | 补齐行业空间、出货量、份额与产能证据 |",
            f"| 海外映射与对标 | {ovs_state} | {ovs_date} | 用于验证海外需求景气与估值锚 |",
            f"| 用户关注点 | 已纳入 | {generated.isoformat(timespec='minutes')} | 作为待验证假设，不直接当作事实 |",
        ])

    @staticmethod
    def _default_nodes(chain_name: str, focus: str) -> list[dict[str, Any]]:
        return [
            {
                "id": uuid.uuid4().hex,
                "node_type": node_type,
                "node_name": name,
                "description": f"{chain_name}：{name}。关注点：{focus or '未填写'}",
                "related_industries": [],
                "related_stocks": [],
                "key_metrics": {},
                "risk_factors": [],
                "source_list": [],
                "confidence": "low" if node_type == "risk" else "medium",
            }
            for node_type, name in NODE_TEMPLATES
        ]

    def generate(self, data: dict[str, Any]) -> dict[str, Any]:
        chain_name = str(data.get("chain_name") or "").strip()
        if not chain_name:
            raise ValueError("产业链名称不能为空")
        profile_id = str(data.get("profile_id") or "")
        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("模型配置不存在或未启用")
        api_key = None if is_keyless_profile(profile) else self.secrets.get(profile_id)
        if not api_key and not is_keyless_profile(profile) and not getattr(self.client, "supports_mock_fallback", False):
            raise ValueError("该模型尚未保存 API Key")
        focus = str(data.get("focus") or "").strip()
        depth = "unified"
        generated = datetime.now(SHANGHAI)
        sealed_snapshot = data.get("_sealed_snapshot") if isinstance(data.get("_sealed_snapshot"), dict) else None
        snapshot = (
            self._input_from_sealed_snapshot(sealed_snapshot, chain_name, focus)
            if sealed_snapshot else self._input_snapshot(chain_name, focus)
        )
        prompt = self.prompts.render("industry_chain_report", {
            "chain_name": chain_name,
            "date": generated.date().isoformat(),
            "depth": depth,
            "focus": focus or "无",
            "input_snapshot": json.dumps(snapshot, ensure_ascii=False),
        })
        research_context = snapshot_context(sealed_snapshot)
        answer, usage = self.client.complete(
            profile,
            api_key,
            [{"role": "system", "content": EVIDENCE_RULES + "\n" + prompt.text}, {"role": "user", "content": context_prompt(research_context)}],
            module_name="industry_chain_report",
            prompt_version=f"industry_chain_report-{prompt.version}",
            input_summary=f"{chain_name} {focus}"[:500],
            response_format="markdown",
        )
        answer, coverage = append_question_check(answer, research_context)
        title = f"{chain_name}产业链研究 - {generated.strftime('%Y-%m-%d %H:%M')}"
        source_table = snapshot_provenance_table(sealed_snapshot) if sealed_snapshot else ""
        markdown = "\n\n".join(filter(None, [f"# {title}", source_table, self._premise_table(snapshot, generated), answer.strip()]))
        if sealed_snapshot:
            source_list = [{
                "data_type": item.get("data_type"),
                "original_source": item.get("original_source"),
                "fetched_at": item.get("fetched_at"),
                "data_cutoff": item.get("data_cutoff"),
                "status": item.get("status"),
                "is_secondary_calculation": item.get("is_secondary_calculation"),
                "primary_source_verified": item.get("primary_source_verified"),
            } for item in sealed_snapshot.get("items") or []]
        else:
            source_list = [
                {"type": "industry_cache", "path": (snapshot.get("industry_cache") or {}).get("_path")},
                {"type": "overseas_cache", "path": (snapshot.get("overseas_cache") or {}).get("_path")},
            ]
        return self.db.save_industry_chain_report({
            "chain_name": chain_name,
            "report_date": generated.date().isoformat(),
            "report_title": title,
            "report_markdown": markdown,
            "report_json": {"research_session_id": research_context.get("id"), "question_coverage": coverage, "usage": usage, "focus": focus, "depth": depth, "snapshot_id": snapshot.get("snapshot_id")},
            "input_data_snapshot": snapshot,
            "source_list": source_list,
            "nodes": data.get("nodes") or self._default_nodes(chain_name, focus),
            "model_name": str(profile.get("model") or ""),
            "prompt_version": f"industry_chain_report-{prompt.version}",
            "snapshot_id": snapshot.get("snapshot_id"),
        })
