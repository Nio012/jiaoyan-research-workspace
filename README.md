# 椒盐研究 · 统一投研工作台（Jiaoyan Research Workspace）

> 面向 A 股 / 港股个人深度基本面研究与多维度决策总控的开源本地工作台（**研究辅助与风险提示系统，严禁自动下单，人工最终决策**）。

- **在线公开体验页（GitHub Pages 纯静态演示版）**：<https://nio012.github.io/jiaoyan-research-workspace/>
- **配套开源 ETF 资金流看板**：<https://github.com/Nio012/jiaoyan-etf-flow>（在线版：<https://nio012.github.io/jiaoyan-etf-flow/>）

> **安全、隐私与零共享流量声明（BYOK 模式）**
> 1. **在线体验页为纯静态脱敏演示站**：所有展示数据均为打包好的公开示例快照，**不会调用作者的任何大模型 API、数据源接口或服务器流量**。
> 2. **本地密钥与请求安全**：克隆运行后，所有大模型 API Key 与数据源密钥均由您自行在本地「模型设置」或 `.env` 中配置；macOS 通过 `security -i` 经标准输入写入系统 Keychain（不出现在进程命令行参数中），Linux/Windows 采用 `0600` 权限原子文件存储；本地 Web 服务启用 **Host 白名单（防 DNS 重绑定）+ Origin 校验 + 进程级 CSRF Token + 严格 `application/json` 校验**。
> 3. **本地明文存储提示**：您的研究报告、交易归因、观察池配置及大模型 `prompt_logs` 审计记录默认以明文形式保存在本机 `data_cache/advisor_web.sqlite3` 中，请妥善保管本机磁盘访问权限并按需清理 `data_cache/` 目录。
> 4. **公开行情与可选数据源说明**：除同花顺 fuyao MCP 与东方财富 API 等 BYOK 接口外，个股深度研究模块还会按需调用腾讯、新浪、东方财富公开页面、同花顺 F10 与巨潮资讯等非官方公开接口（已内置限频），此类公开接口可能随上游站点调整而限频或失效；通达信 `mootdx` 通道为**默认可选扩展**（仅当当前环境安装 `mootdx` 或配置 `MOOTDX_PYTHON` 时启用，未安装时自动跳过且不影响核心功能）。

---

## 核心功能全景

1. **统一「决策总览」驾驶舱（默认首页）**
   - **顶层总控定调 & ⚡ 一键全量推演**：支持一键异步串联「刷新双温度计与 ETF 资金流 → 可选联动执行盘前推演 → 聚合全维度数据与外部投喂研报输出统一综合研判」，带实时进度跟踪与历史归档。
   - **双温度计白盒仪表盘（全透明可展开子项评分）**：
     - **① 广义宏观与政策流动性温度计**：追踪中国央行公开市场逆回购（OMO）当日投放/到期/净投放（支持自动抓取 + 页面 5 秒手工校准）、中国 10Y/2Y 国债收益率、美国 10Y 美债收益率与中美利差、VIX 恐慌指数、美元指数 DXY、美元兑人民币及央行/证监会/美联储政策快讯流。
     - **② A 股市场情绪与筹码温度计（对标同花顺/东方财富情绪维度）**：直连同花顺 fuyao MCP 实时采集全 A 两市成交额、涨跌停广度、封板率、最高连板高度、同花顺人气前 5，叠加东方财富全市场两融余额/单日融资净买入与国家队 ETF 20 日净申赎及 250 日分位，并自动按日持久化 SQLite 历史序列（满 10 日切换历史滚动分位）。
   - **外部研报与宏观/行业资料投喂箱**：支持上传 PDF/Word/MD/TXT 研报自动提取正文，或直接粘贴摘要，按需勾选纳入全量推演上下文交叉核验。
   - **行业 ETF 资金流 × 研报共振矩阵**：联动 ETF 申赎面板统计 7 大主流行业近 20 日净申赎与区间收益。
   - **硬催化剂 & 风险日历**：维护未来 90 天财报窗、临床/审评、解禁减持、海外云厂 Capex 指引等关键验证节点。
   - **核心观察池 & 组合体检**：按「核心复利底仓 / 景气进攻波段 / 高赔率期权卫星仓」追踪目标权重、风险因子暴露、估值安全区与硬证伪红线，自动预警单因子集中暴露。
2. **「盘前推演」与周度复盘**
   - 支持本地分批采集大盘指数、行业轮动与海外映射，一键生成或由首页全量推演联动触发盘前策略推演报告。
3. **企业基本面深度研究框架 v2.0（A 股 & 港股）**
   - 内置 `skills/enterprise-fundamental-research-skill/` 全链路方法论：商业模式估值锚前置适配、TAM/SAM/SOM 三层空间漏斗、单季/累计双口径真利润穿透、真实净现金与现金跑道、加权 ASP 与上下游剪刀差、资本配置审计、一致预期新鲜度、筹码流动性与 A/H 折溢价、无未来函数日频估值分位、PE 压缩/港股流动性折价/逐管线 rNPV 压力测试。
   - 支持本地上传年报/季报/招股书 PDF/Word/TXT 作为一级来源材料，支持粗读模型 + 精读模型双阶段协作。
4. **行业产业链研究、观点记忆库、无缝「⇄ ETF 申赎」大窗口切换**
5. **通用策略回测引擎（StrategySpec + 自然语言编译 + 多策略同图 PK）**
   - 严格防未来函数（信号日收盘算信号、T+1 成交；纯个股组合走 T+1 开盘价两段收益拆分，ETF 及混合组合统一 T+1 收盘价口径）、个股后复权（HFQ）本地缓存、A 股卖出 `5 bps` 印花税、停牌/一字涨跌停拦截与非杠杆约束（持仓合计恒 `≤ 100%`）。
   - **本地 ETF 历史库说明**：`sector_etf` / `broad_etf` 策略默认读取配套项目 `../etf_flow_dashboard/data/etf_flow.db`（亦可通过环境变量 `ETF_FLOW_DB_PATH` 指定路径）。若仅克隆本仓库而未安装配套 ETF 库，仍可直接运行 `custom`（个股后复权）回测，或运行 `tests/test_backtest_engine.py` 中的离线合成 SQLite/面板测试。
6. **多引擎推理接入（全部自带账号/密钥）**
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
# 国内网络建议使用清华镜像源大幅提速：
pip install -e ".[dev]" -i https://pypi.tuna.tsinghua.edu.cn/simple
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
# 或直接使用 CLI 入口启动本地 Web 服务：
.venv/bin/a-share-advisor-web --host 127.0.0.1 --port 8765
```

浏览器打开 **`http://127.0.0.1:8765`**。

> **首次启动提示**：新环境无本地缓存时，打开首页「决策总览」会自动拉取一次公开宏观与市场快照，耗时约 15–30 秒，请稍候片刻或先点击顶部「模型设置」配置您的 API Key。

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

## 安全边界与非官方公开接口说明

- **仅支持本机回环绑定**：本地 Web 工作台（`advisor.web.server`）强制仅接受回环地址（`127.0.0.1` / `localhost` / `::1`），并启用 Host 白名单、Origin 校验与 CSRF 令牌保护，禁止直接暴露至局域网或公网。
- **非官方公开行情与研报通道声明**：在未配置或耗尽东方财富妙想付费接口额度时，系统支持自动降级至零积分公开通道（东方财富 `push2` 行业/个股/全球接口、`emweb` F10 财务指标、`reportapi`/详情页研报摘录、`search-api-web` 资讯、腾讯 `qt.gtimg.cn` 热备及 Yahoo Finance）。上述公开接口仅供个人本地投研使用，可能受上游频率限制、字段口径变更或延迟影响，**所有数据均须与上市公司原始公告/定期报告核验后方可用于投资决策**。

## 免责声明

本开源项目仅用于个人投资研究、公开数据整理与方法论复盘演示，不构成任何证券投资建议或收益承诺。所有分析结论均需研究者自行核验原始公告并独立承担投资决策责任。
