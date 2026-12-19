# FCFF DCF 模型模板

## 使用说明

先声明估值日、报表货币、估值货币、汇率与日期、金额单位和稀释股本单位。历史数据使用公司披露口径并记录来源；预测数据标记为模型计算。悲观、基准和乐观情景分别建表，不使用一列数据加任意百分比冒充情景。

## 字段定义

| 字段 | 定义与口径 |
|---|---|
| Revenue | 营业收入，按主要业务量价或分部驱动预测 |
| Revenue Growth | 本期 Revenue / 上期 Revenue - 1 |
| EBIT Margin | EBIT / Revenue，剔除与口径不一致的一次性项目 |
| EBIT | 息税前经营利润 |
| Tax Rate | 可持续现金税率，不机械等于名义税率 |
| NOPAT | EBIT × (1 - Tax Rate) |
| D&A | 折旧与摊销，与固定/无形资产和Capex一致 |
| Capex | 资本开支，区分维持性与成长性 |
| NWC | 经营性流动资产 - 经营性流动负债 |
| ΔNWC | 本期 NWC - 上期 NWC |
| FCFF | NOPAT + D&A - Capex - ΔNWC |
| Discount Factor | 1 / (1 + WACC)^t |
| PV of FCFF | FCFF × Discount Factor |
| Terminal Value | 末年FCFF × (1+g) / (WACC-g) |
| Enterprise Value | 显性期PV之和 + 终值PV |
| Net Debt | 有息债务及类债务 - 现金及可用现金等价物 |
| Equity Value | EV - Net Debt + Non-operating Assets - Minority Interest |
| Diluted Shares | 含期权、可转债和股权激励影响的稀释股本 |
| Per Share Value | Equity Value / Diluted Shares |

## 历史财务表

| 年份 | Revenue | Revenue Growth | EBIT Margin | EBIT | Tax Rate | NOPAT | D&A | Capex | NWC | ΔNWC | FCFF | 来源 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|

## 情景假设表

| 假设 | 悲观 | 基准 | 乐观 | 业务依据 | 来源/属性 |
|---|---:|---:|---:|---|---|
| Revenue Growth |  |  |  |  | 模型计算 |
| EBIT Margin |  |  |  |  | 模型计算 |
| Tax Rate |  |  |  |  | 模型计算 |
| D&A / Revenue |  |  |  |  | 模型计算 |
| Capex / Revenue |  |  |  |  | 模型计算 |
| NWC / Revenue |  |  |  |  | 模型计算 |
| WACC |  |  |  |  | 模型计算 |
| 永续增长率 g |  |  |  |  | 模型计算 |

## FCFF 预测表

| 年份 | Revenue | Revenue Growth | EBIT Margin | EBIT | Tax Rate | NOPAT | D&A | Capex | NWC | ΔNWC | FCFF | Discount Factor | PV of FCFF |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|

## 价值桥与校验

```text
Enterprise Value
- Net Debt
+ Non-operating Assets
- Minority Interest
= Equity Value
/ Diluted Shares
= Per Share Value
```

最后记录终值占EV比例、三情景价值、当前价格隐含假设、单位勾稽结果和模型缺陷。WACC必须大于g；每股价值必须能乘回股权价值；市值必须能与股价×股本勾稽。
