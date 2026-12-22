from pathlib import Path

from advisor.data.schema import ResearchReport


def _join(values) -> str:
    return "、".join(map(str, values)) if values else "暂无"


def render_markdown(report: ResearchReport, path: Path) -> Path:
    r = report
    top = r.industry_ranking[:6]
    lines = [
        f"# A 股{'每日' if r.frequency == 'daily' else '每周'}策略简报 - {r.date}", "",
        "> 本报告仅用于研究辅助，不构成投资建议或交易指令；人是最终决策者。", "",
        f"> 数据模式：{r.analysis_mode}｜数据截至：{r.data_as_of}｜{r.scenario_note}", "",
        "## 1. 今日结论", "",
        f"- 市场状态：{r.market_regime.status}", f"- 仓位倾向：{r.market_regime.suggested_equity_exposure}",
        f"- 主线方向：{_join(x.industry for x in top[:3])}", f"- 最大风险：{_join(r.market_regime.risk_points or r.data_quality.warnings[:1])}",
        f"- 今日优先事项：核验主线行业强度、公司公告和风险触发条件", "",
        "## 2. 前一晚海外市场映射", "", "| A股方向 | 海外代理 | 方向 | 单日表现 | 置信度 |", "|---|---|---:|---:|---|",
    ]
    for x in r.overseas_mapping:
        lines.append(f"| {x['a_share_industry']} | {_join(x['overseas_tickers'])} | {x['direction']} | {x['return']:.2%} | {x['confidence']} |")
    lines += ["", "- 提示：海外市场只作为映射信号，不是 A 股直接交易依据。", "", "## 2.1 国际政治与政策事件", ""]
    if r.geopolitical_events:
        for event in r.geopolitical_events:
            lines += [f"### {event.get('event_type', '事件')}", "", f"- 摘要：{event.get('summary', '数据缺失')}", f"- 来源：{event.get('source', '数据缺失')}", f"- A股映射：{_join(event.get('a_share_mapping', []))}", f"- 置信度：{event.get('confidence', '低')}", f"- 核验：{event.get('verification', '待核验')}", ""]
    else:
        lines += ["- 数据缺失：本次运行未获得可追溯国际政治事件，不做事实推断。", ""]
    lines += ["## 3. 国内宏观与政策", "", f"- 流动性：{r.macro_analysis.get('liquidity', '数据缺失')}", f"- 政策：{r.macro_analysis.get('policy_bias', '数据缺失')}", f"- 宏观状态：{r.macro_analysis.get('macro_regime', '数据缺失')}", f"- 受益方向：{_join(r.macro_analysis.get('favored_sectors', []))}", f"- 风险：{_join(r.macro_analysis.get('risk_points', []))}", "", "## 4. A 股市场状态", "", f"- 结论：{r.market_regime.status}；{'; '.join(r.market_regime.reasoning)}", f"- 仓位区间：{r.market_regime.suggested_equity_exposure}（仅为研究风险预算参考）", "", "## 5. 行业轮换排名", "", "| 排名 | 行业 | 总分 | 趋势 | 相对强弱 | 资金 | 基本面 | 催化 | 风险扣分 | 结论 |", "|---:|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for x in r.industry_ranking:
        lines.append(f"| {x.rank} | {x.industry} | {x.total_score:.1f} | {x.trend_score:.1f} | {x.relative_strength_score:.1f} | {x.moneyflow_score:.1f} | {x.fundamental_score:.1f} | {x.catalyst_score:.1f} | {x.risk_score:.1f} | {x.conclusion} |")
    lines += ["", "## 6. 重点行业分析", ""]
    for x in r.focus_industries:
        lines += [f"### {x['industry']}", "", f"- 结论：{x['conclusion']}", f"- 风险：{x['risk']}", f"- 置信度：{x['confidence']}", ""]
    lines += ["## 7. 龙头候选", ""]
    for x in r.industry_leaders:
        lines += [f"### {x['industry']}", "", f"- 基本面龙头：{_join(x['fundamental_leaders'])}", f"- 趋势龙头：{_join(x['trend_leaders'])}", f"- 弹性龙头：{_join(x['elastic_leaders'])}", f"- 入选理由：{x['candidate_reason']}", f"- 风险提示：{x['risk_note']}", ""]
    lines += ["## 8. 龙头个股深度分析", ""]
    for x in r.stock_analysis:
        f, n, t, c = x["fundamentals"], x["news"], x["technical"], x["conclusion"]
        lines += [f"### {x['code']} {x['name']}", "", "#### 基本面", "", f"- 增长：营收 {f['revenue_growth']}%，净利润 {f['profit_growth']}%", f"- 盈利质量：ROE {f['roe']}%，毛利率 {f['gross_margin']}%，经营现金流质量 {f['operating_cashflow_quality']}", f"- 估值：PE {f['pe']}，PB {f['pb']}", "", "#### 消息面", "", f"- 结论：{n['conclusion']}", f"- 风险：{n['risk_note']}", "", "#### 技术面", "", f"- 技术状态：{t['rating']}（{t['score']}分）", f"- 动量：RSI {t['rsi']}，MACD {t['macd']}", f"- 支撑压力：MA20 {t['support_ma20']} / MA60 {t['support_ma60']} / 120日高点 {t['pressure_120d']}", f"- 风险信号：{_join(t['risk_flags'])}", "", "#### 综合结论", "", f"- 关注级别：{c['attention_level']}", f"- 操作含义：{c['action_meaning']}（非买卖指令）", f"- 观察触发条件：{c['watch_trigger']}", f"- 风险触发条件：{c['risk_trigger']}", f"- 置信度：{c['confidence']}", ""]
    lines += ["## 9. 操作建议", "", f"- 可关注：{_join(r.action_suggestions.get('focus'))}", f"- 等回调：{_join(r.action_suggestions.get('wait_for_pullback'))}", f"- 降低关注：{_join(r.action_suggestions.get('reduce_attention'))}", "", "## 10. 明日 / 下周关注", ""]
    lines += [f"- {x}" for x in r.next_watch_items]
    lines += ["", "## 数据质量", "", f"- 缺失源：{_join(r.data_quality.missing_sources)}", f"- 过期缓存：{_join(r.data_quality.stale_sources)}", f"- 警告：{_join(r.data_quality.warnings)}", ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
