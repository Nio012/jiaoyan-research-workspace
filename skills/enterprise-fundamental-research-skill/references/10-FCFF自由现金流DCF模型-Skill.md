# FCFF 自由现金流 DCF 模型

## 模型定位

DCF 用于检验一组业务与现金流假设是否能解释当前价格，不是精确目标价机器。仅在收入、利润率、资本开支和营运资本可形成可审计假设时输出每股价值；数据不足时输出模型骨架、缺口和需要验证的数据。

## 公式

```text
NOPAT = EBIT × (1 - Tax Rate)
FCFF = EBIT × (1 - Tax Rate) + D&A - Capex - ΔNWC
Terminal Value = 最后一年度 FCFF × (1 + g) / (WACC - g)
EV = 显性预测期 FCFF 折现值 + 终值折现值
Equity Value = EV - Net Debt + Non-operating Assets - Minority Interest
Per Share Value = Equity Value / Diluted Shares
```

## 建模步骤

1. 整理至少三至五年 Revenue、EBIT、税率、D&A、Capex、NWC 和 FCFF，统一币种、单位与会计口径。
2. 按业务分部、量价、份额、产能或客户需求预测收入；解释显性期长度与增长收敛路径。
3. 以单位经济、竞争格局和固定成本吸收预测 EBIT Margin，不机械外推峰值利润率。
4. 使用可持续现金税率，单列亏损抵税、税收优惠和地区税率变化。
5. 将 D&A 与存量资产、资本开支和会计年限连接；区分维持性与成长性 Capex。
6. 用应收、存货、合同资产、应付或 NWC/Revenue 预测营运资本，不把现金流改善建立在永久拖欠供应商上。
7. WACC 明示无风险利率、风险溢价、Beta、债务成本、税盾和目标资本结构；参数日期与估值日一致。
8. 永续增长率低于 WACC，并与长期名义经济增长、行业成熟度和再投资回报匹配。
9. 建立悲观、基准、乐观三情景；每个情景都要有业务依据，而不是统一上下浮动。
10. 对 WACC×g、收入 CAGR×EBIT Margin、Capex/Revenue×NWC/Revenue 做敏感性；必要时增加估值倍数交叉验证。
11. 通过求解使模型价值等于当前 EV 的参数，反推隐含收入 CAGR、EBIT Margin、FCF Margin 或永续增长率。
12. 调用 `references/09-估值单位校验与模型自检.md`，记录模型缺陷和终值占比。

## 输出模板

```markdown
## FCFF 自由现金流 DCF 模型
### 模型定位
### 历史财务数据整理
| 年份 | Revenue | EBIT | Tax Rate | D&A | Capex | NWC | ΔNWC | FCFF |
|---|---:|---:|---:|---:|---:|---:|---:|---:|

### 核心预测假设
| 假设项 | 悲观情景 | 基准情景 | 乐观情景 | 依据 |
|---|---:|---:|---:|---|

### FCFF 预测
| 年份 | Revenue | Revenue Growth | EBIT Margin | EBIT | NOPAT | D&A | Capex | ΔNWC | FCFF | Discount Factor | PV of FCFF |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|

### 终值计算
### 企业价值
### 股权价值
### 每股价值
### 敏感性分析
### 当前市值隐含假设
### 模型缺陷
### 单位校验
### DCF 结论
```

若终值占 EV 比例过高、WACC 与 g 轻微变化导致价值剧烈波动、显性期现金流长期为负或模型依赖未经核验的新业务，必须降低结论置信度并明确说明。
