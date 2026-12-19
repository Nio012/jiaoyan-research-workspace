# 椒盐研究 · 统一投研工作台（Jiaoyan Research Workspace）

> 面向 A 股 / 港股个人深度基本面研究与多维度决策总控的开源本地工作台（**研究辅助与风险提示系统，严禁自动下单，人工最终决策**）。

- **在线公开体验页（GitHub Pages 纯静态演示版）**：<https://nio012.github.io/jiaoyan-research-workspace/>
- **配套开源 ETF 资金流看板**：<https://github.com/Nio012/jiaoyan-etf-flow>（在线版：<https://nio012.github.io/jiaoyan-etf-flow/>）

> **安全与零共享流量声明（BYOK 模式）**
> 1. **在线体验页为纯静态脱敏演示站**：所有展示数据均为打包好的公开示例快照，**不会调用作者的任何大模型 API、数据源接口或服务器流量**。
> 2. **本地部署完全由您自主配置密钥**：克隆运行后，所有大模型 API Key 与数据源密钥均由您自行在本地「模型设置」或 `.env` 中配置；macOS 默认存入系统 Keychain，Linux/Windows 存入本机 `0600` 受限文件，绝不上传第三方。

---

## 核心功能全景

1. **统一「决策总览」驾驶舱（默认首页）**
   - **顶层总控定调**：聚合宏观风偏体温计与国家队 ETF 双因子信号，给出环境定调、仓位风险预算区间与风格倾向提示。
   - **宏观风偏体温计**：接入同花顺 fuyao MCP 实时采集 7 大核心宽基/风格指数、全 A 两市成交额、风格剪刀差（成长 vs 红利 / 小盘 vs 大盘 / 科创 vs 沪深300）及涨跌停封板率，给出透明 0–100 分温度读数。
   - **行业 ETF 资金流 × 研报共振矩阵**：联动 ETF 申赎面板统计 7 大主流行业近 20 日净申赎与区间收益。
   - **硬催化剂 & 风险日历**：维护未来 90 天财报窗、临床/审评、解禁减持、海外云厂 Capex 指引等关键验证节点。
   - **核心观察池 & 组合体检**：按「核心复利底仓 / 景气进攻波段 / 高赔率期权卫星仓」追踪目标权重、风险因子暴露、估值安全区与硬证伪红线，自动预警单因子集中暴露。
   - **✦ 一键综合研判**：将上述全部实时快照打包送入您配置的推理模型，输出 1 页结构化统一决策结论并历史归档。
2. **企业基本面深度研究框架 v2.0（A 股 & 港股）**
   - 内置 `skills/enterprise-fundamental-research-skill/` 全链路方法论：商业模式估值锚前置适配、TAM/SAM/SOM 三层空间漏斗、单季/累计双口径真利润穿透、真实净现金与现金跑道、加权 ASP 与上下游剪刀差、资本配置审计、一致预期新鲜度、筹码流动性与 A/H 折溢价、无未来函数日频估值分位、PE 压缩/港股流动性折价/逐管线 rNPV 压力测试。
   - 支持本地上传年报/季报/招股书 PDF/Word/TXT 作为一级来源材料，支持粗读模型 + 精读模型双阶段协作。
3. **盘前/周度研究报告、行业产业链研究、观点记忆库**
4. **无缝集成「⇄ ETF 申赎」大窗口切换**（支持单窗秒切或独立窗口双开对照）
5. **多引擎推理接入（全部自带账号/密钥）**
   - 支持任意 **OpenAI / OpenAI-compatible** 接口（DeepSeek、Gemini 官方 API、阿里百炼、GLM 等）；
   - 支持本机已登录 CLI 引擎：**Antigravity CLI（`agy_cli`）** 与 **Codex CLI（`codex_cli`）**，免填 API Key。

---

## 快速本地部署（3 分钟运行）

### 1. 克隆并安装依赖（Python >= 3.11）

```bash
git clone https://github.com/Nio012/jiaoyan-research-workspace.git
cd jiaoyan-research-workspace

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. 配置您自己的数据源（可选，推荐）

```bash
cp .env.example .env
```

按需在 `.env` 中填入您自己的密钥：
- `FUYAO_API_KEY`：您自己的同花顺 fuyao（扶摇）MCP Key（开启宏观风偏体温计与同花顺 4 通道实时数据）；
- `EM_API_KEY`：您自己的东方财富数据 API Key（也可直接在启动后的网页「模型设置 → 东方财富数据」中保存）；
- `ETF_DASHBOARD_URL`：可选，默认指向本地 `http://127.0.0.1:8766`（可配套克隆 [jiaoyan-etf-flow](https://github.com/Nio012/jiaoyan-etf-flow) 启动在 `8766` 端口实现本地实时联动）。

### 3. 启动工作台

```bash
chmod +x scripts/launch_workspace.sh
./scripts/launch_workspace.sh
```

浏览器打开 **`http://127.0.0.1:8765`**。

### 4. 配置您自己的推理模型（BYOK）

进入右上角 **「模型设置」**：
- **使用 API Key**：选择或新增 `OpenAI` / `DeepSeek` / `Gemini 官方 API` / `阿里百炼` 或任意兼容 OpenAI 协议的模型，填入您自己的 API Key 保存即可。
  - *Gemini 官方 OpenAI 兼容配置已预置*：Base URL 为 `https://generativelanguage.googleapis.com/v1beta/openai`，填入您自己的 Google AI Studio Key 即可。
- **使用本机 CLI 账户（免 Key）**：
  - 安装并登录 `agy`（`brew install --cask antigravity-cli`）后即可直接选择预置的 **「Antigravity 本机分析」**；
  - 安装并登录 `codex` 后即可直接选择 **「Codex 本机分析」**。

---

## 配套双开 ETF 申赎面板（可选）

如需在本地同时联动实时 ETF 申赎与资金流数据：

```bash
git clone https://github.com/Nio012/jiaoyan-etf-flow.git
cd jiaoyan-etf-flow
pip install -r requirements.txt
python3 -m uvicorn backend.main:app --host 127.0.0.1 --port 8766
```

启动后，椒盐研究工作台（`8765`）顶部的 **「⇄ ETF 申赎」** 与「决策总览」中的国家队/行业 ETF 资金流模块会自动在线联动。

---

## 运行测试

```bash
ADVISOR_DATA_MODE=mock PYTHONPATH=src .venv/bin/python -m pytest -q
```

## 免责声明

本开源项目仅用于个人投资研究、公开数据整理与方法论复盘演示，不构成任何证券投资建议或收益承诺。所有分析结论均需研究者自行核验原始公告并独立承担投资决策责任。
