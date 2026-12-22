const state = {
  research_sessions: [],
  activeResearchSession: null,
  reports: [],
  stock_reports: [],
  industry_reports: [],
  trades: [],
  attributions: [],
  profiles: [],
  conversations: [],
  ideas: [],
  pipeline: {},
  datasources: {},
  settings: {},
  activeReport: null,
  activeReportMarkdown: "",
  activeStockReport: null,
  activeStockMarkdown: "",
  activeIndustryReport: null,
  activeIndustryMarkdown: "",
  activeAttribution: null,
  activeConversation: null,
  activeProfile: null,
  lastPipelinePollAt: 0,
  etfUrl: "http://127.0.0.1:8766",
  etfLoaded: false,
  overview: null,
  activeSynthMarkdown: "",
};

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function getCsrfToken() {
  return document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  const csrf = getCsrfToken();
  if (csrf) headers["X-CSRF-Token"] = csrf;
  const response = await fetch(path, { ...options, headers });
  const data = await response.json().catch(() => ({ error: "响应格式错误" }));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

const researchStageNames = {
  queued: "等待开始",
  collecting: "正在重新采集数据",
  validating: "正在核验并封存快照",
  snapshot_ready: "数据快照已封存",
  analyzing: "正在调用所选模型分析",
  analyzing_rough: "正在粗读年报/季报材料",
  analyzing_final: "正在精读并生成个股报告",
  completed: "已完成",
  collection_failed: "采集失败",
  analysis_failed: "分析失败",
  failed: "运行失败",
};

function todayShanghaiDate() {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(new Date()).filter((item) => item.type !== "literal").map((item) => [item.type, item.value])
  );
  return `${parts.year}-${parts.month}-${parts.day}`;
}

function secondsSince(value, fallbackStartedAt) {
  const parsed = Date.parse(value || "");
  const started = Number.isNaN(parsed) ? fallbackStartedAt : parsed;
  return Math.max(0, Math.round((Date.now() - started) / 1000));
}

function formatDuration(seconds) {
  const value = Math.max(0, Math.round(Number(seconds) || 0));
  if (value < 60) return `${value}秒`;
  const minutes = Math.floor(value / 60);
  const rest = value % 60;
  if (minutes < 60) return rest ? `${minutes}分${rest}秒` : `${minutes}分钟`;
  const hours = Math.floor(minutes / 60);
  const minuteRest = minutes % 60;
  return minuteRest ? `${hours}小时${minuteRest}分钟` : `${hours}小时`;
}

function formatElapsed(run, startedAt) {
  return ` · 已用 ${formatDuration(secondsSince(run.created_at, startedAt))}`;
}

function formatEta(run, startedAt) {
  const total = Number(run.progress_total || 0);
  const completed = Number(run.progress_completed || 0);
  const stageElapsed = secondsSince(run.updated_at || run.created_at, startedAt);
  if (run.stage === "analyzing_final") {
    const normalSeconds = 360;
    const remaining = Math.max(0, normalSeconds - stageElapsed);
    if (remaining > 0) return ` · 预计还需约 ${formatDuration(remaining)}`;
    return " · 已超出常规耗时，仍在等待模型";
  }
  if (run.stage === "analyzing_rough") {
    const normalSeconds = 180;
    const remaining = Math.max(0, normalSeconds - stageElapsed);
    if (remaining > 0) return ` · 预计还需约 ${formatDuration(remaining)}`;
    return " · 粗读耗时偏长，仍在等待模型";
  }
  if (total > 0 && completed > 0 && completed < total) {
    const elapsedSeconds = Math.max(1, secondsSince(run.created_at, startedAt));
    const remainingSeconds = Math.ceil(((total - completed) * elapsedSeconds) / completed);
    return ` · 预计还需约 ${formatDuration(remainingSeconds)}`;
  }
  if (["analyzing_rough", "analyzing_final"].includes(run.stage)) return " · 预计还需约 1–3 分钟";
  return "";
}

async function pollResearchRun(runId, button) {
  const startedAt = Date.now();
  while (true) {
    const run = await api(`/api/research-runs/${runId}`);
    const stage = researchStageNames[run.stage] || run.stage || "处理中";
    const progress = run.progress_total ? ` ${run.progress_completed}/${run.progress_total}` : "";
    const elapsed = formatElapsed(run, startedAt);
    const eta = formatEta(run, startedAt);
    button.textContent = `${stage}${progress}${elapsed}${eta}`;
    if (["completed", "completed_with_gaps"].includes(run.status)) return run;
    if (run.status === "failed") throw new Error(`${stage}失败：${run.error_message || "研究运行失败"}`);
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}

async function startFreshResearch(module, request, button) {
  const run = await api("/api/research-runs", {
    method: "POST",
    body: JSON.stringify({ module, request }),
  });
  return pollResearchRun(run.id, button);
}

function esc(value = "") {
  return String(value).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
}

function formatReportTime(value) {
  if (!value) return "时间未标注";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value).slice(0, 16).replace("T", " ");
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    }).formatToParts(date).filter((item) => item.type !== "literal").map((item) => [item.type, item.value])
  );
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`;
}

function toast(message, error = false) {
  const el = $("#toast");
  if (!el) return;
  el.textContent = message;
  el.className = `toast show${error ? " error" : ""}`;
  clearTimeout(window._toast);
  window._toast = setTimeout(() => { el.className = "toast"; }, error ? 7000 : 3200);
}

async function copyMarkdown(text, label = "报告") {
  if (!text) return toast(`当前没有可复制的${label}`, true);
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
    toast(`已复制${label} Markdown`);
  } catch {
    toast("复制失败，请手动选中复制", true);
  }
}

function safeHref(rawUrl = "") {
  const trimmed = String(rawUrl).trim();
  if (/^(https?:\/\/|mailto:|\/)/i.test(trimmed)) return trimmed;
  return "";
}

function inline(text = "") {
  const tokens = [];
  let output = esc(text).replace(/`([^`]+)`/g, (_match, code) => {
    const token = `\u0000CODE${tokens.length}\u0000`;
    tokens.push(`<code>${code}</code>`);
    return token;
  });
  output = output.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_match, label, url) => {
    const safe = safeHref(url.replace(/&amp;/g, "&"));
    return safe ? `<a href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${label}</a>` : label;
  });
  output = output
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/~~(.+?)~~/g, "<del>$1</del>")
    .replace(/(^|[^*])\*([^*]+)\*(?!\*)/g, "$1<em>$2</em>");
  return output.replace(/\u0000CODE(\d+)\u0000/g, (_match, idx) => tokens[Number(idx)] || "");
}

function markdown(text = "") {
  const lines = String(text || "").split(/\r?\n/);
  let html = "";
  let index = 0;
  let inCode = false;
  while (index < lines.length) {
    const line = lines[index];
    if (line.trim().startsWith("```")) {
      inCode = !inCode;
      html += inCode ? "<pre><code>" : "</code></pre>";
      index += 1;
      continue;
    }
    if (inCode) {
      html += `${esc(line)}\n`;
      index += 1;
      continue;
    }
    if (/^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line)) {
      html += "<hr>";
      index += 1;
      continue;
    }
    if (/^\|.+\|$/.test(line.trim()) && index + 1 < lines.length && /^\|[\s:|-]+\|$/.test(lines[index + 1].trim())) {
      const head = line.trim().split("|").slice(1, -1);
      index += 2;
      const rows = [];
      while (index < lines.length && /^\|.+\|$/.test(lines[index].trim())) {
        rows.push(lines[index].trim().split("|").slice(1, -1));
        index += 1;
      }
      html += `<div class="table-wrap"><table><thead><tr>${head.map((cell) => `<th>${inline(cell.trim())}</th>`).join("")}</tr></thead><tbody>`;
      html += rows.map((row) => `<tr>${row.map((cell) => `<td>${inline(cell.trim())}</td>`).join("")}</tr>`).join("");
      html += "</tbody></table></div>";
      continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      const level = heading[1].length;
      html += `<h${level}>${inline(heading[2])}</h${level}>`;
      index += 1;
      continue;
    }
    if (/^>\s?/.test(line)) {
      const quoteLines = [];
      while (index < lines.length && /^>\s?/.test(lines[index])) {
        quoteLines.push(lines[index].replace(/^>\s?/, ""));
        index += 1;
      }
      let alertClass = "";
      const alertMatch = quoteLines[0]?.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/i);
      if (alertMatch) {
        alertClass = ` class="alert-${alertMatch[1].toLowerCase()}"`;
        const titleMap = { note: "说明", tip: "提示", important: "重点", warning: "风险提示", caution: "警示" };
        const label = titleMap[alertMatch[1].toLowerCase()] || alertMatch[1];
        quoteLines[0] = `**${label}**${alertMatch[2] ? `：${alertMatch[2]}` : ""}`;
      }
      html += `<blockquote${alertClass}>${quoteLines.map((item) => inline(item)).join("<br>")}</blockquote>`;
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      html += "<ul>";
      while (index < lines.length && /^\s*[-*]\s+/.test(lines[index])) {
        html += `<li>${inline(lines[index].replace(/^\s*[-*]\s+/, ""))}</li>`;
        index += 1;
      }
      html += "</ul>";
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      html += "<ol>";
      while (index < lines.length && /^\s*\d+\.\s+/.test(lines[index])) {
        html += `<li>${inline(lines[index].replace(/^\s*\d+\.\s+/, ""))}</li>`;
        index += 1;
      }
      html += "</ol>";
      continue;
    }
    if (!line.trim()) {
      index += 1;
      continue;
    }
    html += `<p>${inline(line)}</p>`;
    index += 1;
  }
  if (inCode) html += "</code></pre>";
  return html;
}

const viewMeta = {
  overview: ["DECISION OVERVIEW", "决策总览"],
  sessions: ["RESEARCH SESSION", "研究会话"],
  reports: ["PREMARKET DEDUCTION", "盘前推演"],
  stocks: ["STOCK DEEP DIVE", "个股分析"],
  industry: ["INDUSTRY CHAIN", "行业研究"],
  attribution: ["ATTRIBUTION REVIEW", "持仓归因"],
  chat: ["TEMPORARY DIALOGUE", "临时对话"],
  ideas: ["THESIS MEMORY", "观点记忆"],
  etf: ["ETF FLOW DASHBOARD", "ETF 申赎"],
  backtest: ["GENERIC BACKTEST ENGINE", "策略回测"],
  settings: ["MODEL & SECRETS", "模型设置"],
};

async function ensureEtfPanel(forceReload = false) {
  const frame = $("#etf-frame");
  const offline = $("#etf-offline");
  const msg = $("#etf-offline-msg");
  const direct = $("#etf-direct-link");
  if (!frame || !offline) return;
  if (state.etfLoaded && !forceReload) {
    offline.hidden = true;
    frame.hidden = false;
    return;
  }
  try {
    const status = await api("/api/etf/status");
    state.etfUrl = status.url || state.etfUrl;
    if (direct) {
      direct.href = state.etfUrl;
      direct.textContent = `直接打开 ${state.etfUrl} ↗`;
    }
    if (status.online) {
      offline.hidden = true;
      frame.hidden = false;
      const targetSrc = status.embed_url || `${state.etfUrl}/?embed=1`;
      if (forceReload || frame.src !== targetSrc) frame.src = targetSrc;
      state.etfLoaded = true;
    } else {
      state.etfLoaded = false;
      frame.hidden = true;
      offline.hidden = false;
      if (msg) msg.textContent = `未检测到本地 ETF 申赎面板（${state.etfUrl}）。请使用桌面快捷脚本同时启动两个服务，然后点击“重新检测并加载”。`;
    }
  } catch (error) {
    state.etfLoaded = false;
    frame.hidden = true;
    offline.hidden = false;
    if (msg) msg.textContent = `检测 ETF 面板状态失败：${error.message}`;
  }
}

function switchView(name, updateHash = true) {
  const normalized = name === "reports" ? "overview" : name;
  const target = viewMeta[normalized] && $(`#view-${normalized}`) ? normalized : "overview";
  $$(".view").forEach((item) => item.classList.remove("active"));
  $$(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.view === target));
  $(`#view-${target}`)?.classList.add("active");
  document.body.classList.toggle("etf-mode", target === "etf");
  $("#view-eyebrow").textContent = viewMeta[target][0];
  $("#view-title").textContent = viewMeta[target][1];
  if ($("#sync-reports")) $("#sync-reports").style.display = target === "overview" ? "" : "none";
  if (target === "etf") ensureEtfPanel(false);
  if (target === "backtest" && !state.backtestMeta) loadBacktestTemplates();
  if (target === "overview" && !state.overview) loadOverview(false);
  if (updateHash && window.location.hash !== `#${target}`) {
    window.history.replaceState(null, "", `#${target}`);
  }
}

function fmtSigned(val, digits = 2, suffix = "") {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const n = Number(val);
  return `${n > 0 ? "+" : ""}${n.toFixed(digits)}${suffix}`;
}

async function loadOverview(userTriggered = false) {
  const btn = $("#ov-refresh");
  const mode = $("#ov-refresh-mode")?.value || "smart";
  if (btn && userTriggered) {
    btn.disabled = true;
    btn.textContent = "刷新中…";
  }
  try {
    const query = userTriggered ? `?refresh_mode=${encodeURIComponent(mode)}` : "?refresh_mode=smart";
    const data = await api(`/api/overview${query}`);
    state.overview = data;
    if (data.pipeline) {
      state.pipeline = data.pipeline;
      renderPipeline();
    }
    renderOverview();
    if (userTriggered) {
      const rs = data.refresh_summary || {};
      toast(`数据刷新完成（复用 ${rs.reused_count ?? 0} 项 · 实时新拉 ${rs.fetched_count ?? 0} 项）`);
    }
  } catch (error) {
    toast(`决策总览加载失败：${error.message}`, true);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "按策略刷新数据";
    }
  }
}

function renderOverview() {
  const ov = state.overview;
  if (!ov) return;
  const headline = ov.headline || {};
  const macro = ov.macro || {};
  const etf = ov.etf || {};
  const sig = etf.latest_signal || null;
  const spreads = macro.style_spreads || {};
  const sent = macro.sentiment || {};

  const pill = $("#ov-stance-pill");
  pill.className = `ov-pill ${headline.tone || "info"}`;
  pill.textContent = headline.stance || "中性震荡";
  $("#ov-budget").textContent = `仓位风险预算：${headline.position_budget || "50%–65%"}`;
  $("#ov-style-tilt").textContent = `风格倾向：${headline.style_tilt || "--"} ｜ 快照时间：${formatReportTime(ov.generated_at)}`;

  const fuyaoList = ov.data_layer?.fuyao_configured || [];
  const activeBriefCount = (ov.briefings || []).filter((b) => b.enabled).length;
  const rs = ov.refresh_summary || {};
  const phaseLabel = rs.market_phase?.label || "市场时钟就绪";
  $("#ov-source-strip").innerHTML = [
    `<span class="ov-src-tag ok">● ${esc(phaseLabel)}</span>`,
    `<span class="ov-src-tag">● 本次分层：复用 ${rs.reused_count ?? 0} 项 · 实时新拉 ${rs.fetched_count ?? 0} 项</span>`,
    `<span class="ov-src-tag ${fuyaoList.length ? "ok" : "warn"}">● 同花顺 fuyao MCP：${fuyaoList.length ? `已接入 ${fuyaoList.length} 通道` : "未配置"}</span>`,
    `<span class="ov-src-tag ${etf.online ? "ok" : "warn"}">● ETF 资金面板：${etf.online ? "在线联动" : "离线（未启动 8766）"}</span>`,
    `<span class="ov-src-tag">● 个股报告：${(ov.latest_reports?.stocks || []).length} 份 ｜ 启用研报：${activeBriefCount} 份 ｜ 活跃观点：${(ov.active_ideas || []).length} 条</span>`,
  ].join("");
  renderOverviewCacheAudit(rs);

  // --- Thermometer 1: Broad Macro & Policy Liquidity (精简核心 4 指标) ---
  const bm = macro.broad_macro || {};
  const bonds = bm.bonds || {};
  const glob = bm.global_anchors || {};
  const omo = bm.pboc_omo || {};
  const bmScore = bm.score;
  $("#ov-macro-score").textContent = bmScore != null ? `${bmScore} / 100` : "--";
  $("#ov-macro-pin").style.left = `${bmScore != null ? Math.max(2, Math.min(98, Number(bmScore))) : 50}%`;
  $("#ov-macro-regime").textContent = `${bm.regime || "等待数据"} ｜ 利率截止 ${bonds.date || "--"}`;

  const netOmo = omo.net_injection_yi;
  const omoDir = netOmo > 0 ? "净投放" : netOmo < 0 ? "净回笼" : "对冲";
  const omoValHtml = netOmo != null
    ? `<b class="${netOmo > 0 ? "c-down" : netOmo < 0 ? "c-up" : ""}">${omoDir} ${Math.abs(Number(netOmo)).toFixed(0)}亿</b><small>${esc(omo.date || "--")}${omo.rate_pct ? ` · ${omo.rate_pct}%` : ""}</small>`
    : `<b>待校准</b><small>点右上角「校准 OMO」</small>`;
  const vix = glob.vix?.value;
  const cny = glob.usdcny?.value;
  $("#ov-macro-metrics").innerHTML = `
    <div class="ov-mini-metric"><span>央行 OMO 逆回购</span>${omoValHtml}</div>
    <div class="ov-mini-metric"><span>中国 10Y 国债</span><b>${bonds.cn10y != null ? `${Number(bonds.cn10y).toFixed(2)}%` : "--"}</b><small>中美利差 ${bonds.cn_us_spread_bp != null ? `${bonds.cn_us_spread_bp}bp` : "--"}</small></div>
    <div class="ov-mini-metric"><span>美国 10Y 美债</span><b class="${bonds.us10y >= 4.5 ? "c-up" : ""}">${bonds.us10y != null ? `${Number(bonds.us10y).toFixed(2)}%` : "--"}</b><small>估值无风险锚</small></div>
    <div class="ov-mini-metric"><span>VIX / 人民币</span><b class="${vix >= 25 ? "c-up" : vix <= 15 ? "c-down" : ""}">${vix != null ? Number(vix).toFixed(1) : "--"} / ${cny != null ? Number(cny).toFixed(2) : "--"}</b><small>VIX ${glob.vix?.change != null ? fmtSigned(glob.vix.change, 2) : "--"}</small></div>
  `;
  renderScoreComponents("#ov-macro-components", bm.components || []);

  // --- Thermometer 2: A-Share Sentiment & Leverage (精简核心 4 指标) ---
  const ms = macro.market_sentiment || {};
  const margin = ms.margin || {};
  const msScore = ms.score ?? macro.temperature;
  $("#ov-sent-score").textContent = msScore != null ? `${msScore} / 100` : "--";
  $("#ov-sent-pin").style.left = `${msScore != null ? Math.max(2, Math.min(98, Number(msScore))) : 50}%`;
  $("#ov-sent-regime").textContent = `${ms.regime || macro.regime || "--"} · ${ms.style_hint || macro.style_hint || ""}`;

  const ntBox = $("#ov-nt-box");
  const ntFlow = sig?.nt_flow_20d;
  ntBox.className = `ov-nt-strip ${sig?.signal === "BUY_HIGH_PROB" ? "buy" : sig?.signal === "SELL_TOP_WARN" ? "sell" : ""}`;
  if (sig) {
    ntBox.innerHTML = `<b>国家队 20D 净申赎 ${fmtSigned(ntFlow, 1, "亿")}</b> ｜ 沪深300分位 ${Number(sig.hs300_pct_250).toFixed(1)}%（创 ${Number(sig.cyb_pct_250).toFixed(1)}% / 科 ${Number(sig.kc50_pct_250).toFixed(1)}%）· ${esc(sig.headline || "")}`;
  } else {
    ntBox.innerHTML = "<b>国家队 ETF 面板离线</b> · 启动本地 8766 服务后自动联动";
  }

  const gvd = spreads.growth_vs_dividend_pp;
  const svl = spreads.small_vs_large_pp;
  $("#ov-sent-metrics").innerHTML = `
    <div class="ov-mini-metric"><span>全 A 两市成交额</span><b>${macro.total_turnover_yi != null ? `${Number(macro.total_turnover_yi).toLocaleString("zh-CN")} 亿` : "--"}</b><small>同花顺沪+深</small></div>
    <div class="ov-mini-metric"><span>涨跌停 / 封板率</span><b>${sent.limit_up_count ?? "--"}涨/${sent.limit_down_count ?? "--"}跌</b><small>封板率 ${sent.seal_rate_pct != null ? `${sent.seal_rate_pct}%` : "--"} · 炸板 ${sent.limit_break_count ?? "--"}</small></div>
    <div class="ov-mini-metric"><span>两融余额 &amp; 净买</span><b>${margin.total_balance_yi != null ? `${(Number(margin.total_balance_yi) / 10000).toFixed(2)}万亿` : "--"}</b><small>单日 ${margin.net_buy_yi != null ? fmtSigned(margin.net_buy_yi, 1, "亿") : "--"}</small></div>
    <div class="ov-mini-metric"><span>成长 vs 红利</span><b class="${gvd > 0 ? "c-up" : gvd < 0 ? "c-down" : ""}">${fmtSigned(gvd, 2, " pp")}</b><small>小盘vs大盘 ${fmtSigned(svl, 2, " pp")}</small></div>
  `;
  renderScoreComponents("#ov-sent-components", ms.components || []);

  // --- Dual-Thermometer Historical Trend × Benchmark Overlay ---
  if (ov.thermometer_history && (ov.thermometer_history.dates || []).length) {
    state.thermoHistory = ov.thermometer_history;
    renderThermometerTrend(state.thermoHistory);
  } else {
    loadThermometerHistory();
  }

  // Policy news feed & user briefings inbox
  renderOverviewNews(bm.policy_news || []);
  renderOverviewBriefings(ov.briefings || []);

  // Synthesis history & merged historical premarket/daily reports archive
  const synths = ov.syntheses || [];
  const histSel = $("#ov-synth-history");
  if (histSel) {
    histSel.innerHTML = synths.length
      ? synths.map((s) => `<option value="${esc(s.id)}">${esc(formatReportTime(s.generated_at))} · ${esc(s.model_name || "模型")}</option>`).join("")
      : '<option value="">暂无历史研判</option>';
  }
  const legacyReports = ov.latest_reports?.daily || state.reports || [];
  renderLegacyReportDropdown(legacyReports);
  if (synths.length) {
    renderOverviewSynthesis(synths[0]);
  }

  // Merged 55-industry rotation, overseas mapping & live geopolitical news
  renderOverviewMarketRotation(ov.market_rotation || {});

  // Broad ETF today price + 20D flow quick strip
  const broadStrip = $("#ov-broad-etf-strip");
  const broadEtfs = ov.broad_etf_snapshot || [];
  if (broadStrip) {
    broadStrip.innerHTML = broadEtfs.length
      ? broadEtfs.map((b) => {
          const pCls = b.today_pct > 0 ? "c-up" : b.today_pct < 0 ? "c-down" : "";
          const fCls = b.flow_20d_yi > 0 ? "c-inflow" : b.flow_20d_yi < 0 ? "c-outflow" : "";
          return `<span class="ov-broad-chip" title="${esc(b.code)} · 20D涨跌 ${fmtSigned(b.ret_20d_pct, 1, "%")} · ${esc(b.price_flow_regime || "")}">
            <b>${esc(b.name.replace("ETF", ""))}</b>
            <span class="${pCls}">${fmtSigned(b.today_pct, 2, "%")}</span>
            <small class="${fCls}">20D ${fmtSigned(b.flow_20d_yi, 0, "亿")}</small>
          </span>`;
        }).join("")
      : "";
  }

  // Sector resonance table (Today Price + 20D/60D Return + 20D/60D/120D Flows)
  const sectors = ov.sector_matrix || [];
  const flowCls = (v) => (typeof v === "number" ? (v > 0 ? "c-inflow" : v < 0 ? "c-outflow" : "") : "");
  const pctCls = (v) => (typeof v === "number" ? (v > 0 ? "c-up" : v < 0 ? "c-down" : "") : "");
  const regimeCls = (txt) => {
    const s = String(txt || "");
    if (s.includes("共振")) return "regime-bull";
    if (s.includes("吸筹")) return "regime-accum";
    if (s.includes("派发")) return "regime-dist";
    if (s.includes("双弱")) return "regime-bear";
    return "";
  };
  $("#ov-sector-tbody").innerHTML = sectors.length
    ? sectors.map((row) => {
        const repBtn = row.matched_industry_report_id
          ? `<button class="link-btn" data-open-ind="${esc(row.matched_industry_report_id)}">研报</button>`
          : '<span class="muted">--</span>';
        const regimeTxt = row.price_flow_regime || row.flow_signal || "--";
        return `<tr>
          <td><b>${esc(row.sector)}</b></td>
          <td class="${pctCls(row.today_pct)}"><b>${fmtSigned(row.today_pct, 2, "%")}</b></td>
          <td><span class="${pctCls(row.ret_20d_pct)}">${fmtSigned(row.ret_20d_pct, 1, "%")}</span> / <span class="${pctCls(row.ret_60d_pct)}">${fmtSigned(row.ret_60d_pct, 1, "%")}</span></td>
          <td><span class="${flowCls(row.flow_20d_yi)}">${fmtSigned(row.flow_20d_yi, 1, "亿")}</span> / <span class="${flowCls(row.flow_60d_yi)}">${fmtSigned(row.flow_60d_yi, 1, "亿")}</span></td>
          <td class="${flowCls(row.flow_120d_yi)}">${fmtSigned(row.flow_120d_yi, 1, "亿")}</td>
          <td><span class="tag ${regimeCls(regimeTxt)}">${esc(regimeTxt)}</span></td>
          <td>${repBtn}</td>
        </tr>`;
      }).join("")
    : '<tr><td colspan="7" class="muted">ETF 面板未在线且未检测到本地 ETF 申赎库</td></tr>';
  $$("#ov-sector-tbody [data-open-ind]").forEach((btn) => {
    btn.onclick = async () => {
      await openIndustryReport(btn.dataset.openInd);
      switchView("industry");
    };
  });

  // Fuyao core indices table
  const indices = macro.indices || [];
  $("#ov-indices-tbody").innerHTML = indices.length
    ? indices.map((idx) => {
        const cls = idx.change_pct > 0 ? "c-up" : idx.change_pct < 0 ? "c-down" : "";
        return `<tr>
          <td><b>${esc(idx.name)}</b> <small class="muted">${esc(idx.code)}</small></td>
          <td>${esc(idx.group)}</td>
          <td>${idx.last_price != null ? Number(idx.last_price).toFixed(2) : "--"}</td>
          <td class="${cls}">${fmtSigned(idx.change_pct, 2, "%")}</td>
          <td>${idx.turnover_yi != null ? Number(idx.turnover_yi).toFixed(1) : "--"}</td>
        </tr>`;
      }).join("")
    : `<tr><td colspan="5" class="muted">${esc((macro.data_gaps || ["暂无指数快照"]).join("；"))}</td></tr>`;

  // Catalysts list
  renderOverviewCatalysts(ov.catalysts || []);

  // Portfolio watchlist & risk health
  renderOverviewPortfolio(ov.portfolio || {});
}

function renderScoreComponents(selector, comps) {
  const el = $(selector);
  if (!el) return;
  el.innerHTML = comps.length
    ? comps.map((c) => `
        <div class="ov-comp-row">
          <b>${esc(c.name)}</b>
          <span>${esc(c.value)}</span>
          <span class="c-inflow">${Number(c.score).toFixed(0)}分 (${Math.round((c.weight || 0) * 100)}%)</span>
          <small class="muted">${esc(c.source || "")} · ${esc(c.note || "")}</small>
        </div>`).join("")
    : '<p class="muted">暂无可用子项</p>';
}

async function loadThermometerHistory(force = false) {
  const days = Number(state.thermoDays || 60);
  const bm = $("#ov-trend-benchmark")?.value || state.thermoBenchmark || "sh000300";
  state.thermoDays = days;
  state.thermoBenchmark = bm;
  try {
    const data = await api(`/api/overview/thermometer-history?days=${days}&benchmark=${encodeURIComponent(bm)}${force ? "&refresh=1" : ""}`);
    state.thermoHistory = data;
    renderThermometerTrend(data);
  } catch (err) {
    const wrap = $("#ov-trend-chart-wrap");
    if (wrap) wrap.innerHTML = `<div class="empty-state"><span>历史趋势加载失败：${esc(err.message)}</span></div>`;
  }
}

function renderThermometerTrend(hist) {
  const wrap = $("#ov-trend-chart-wrap");
  const statsEl = $("#ov-trend-stats");
  const footEl = $("#ov-trend-foot");
  if (!wrap || !hist) return;

  const dates = hist.dates || [];
  const macroArr = hist.macro_scores || [];
  const sentArr = hist.sentiment_scores || [];
  const bmPct = hist.benchmark_pct || [];
  const bmClose = hist.benchmark_close || [];
  const bmName = hist.benchmark?.name || "沪深300";
  const mSt = hist.stats?.macro || {};
  const sSt = hist.stats?.sentiment || {};

  // Sync top thermometer card 5D delta badges
  const setDeltaBadge = (sel, d5, d20) => {
    const el = $(sel);
    if (!el) return;
    if (d5 == null && d20 == null) {
      el.textContent = "--";
      el.className = "ov-delta-pill";
      return;
    }
    const cls = d5 > 0 ? "up" : d5 < 0 ? "down" : "";
    el.className = `ov-delta-pill ${cls}`;
    el.textContent = `5D ${fmtSigned(d5, 1)} / 20D ${fmtSigned(d20, 1)}`;
  };
  setDeltaBadge("#ov-macro-delta", mSt.delta_5d, mSt.delta_20d);
  setDeltaBadge("#ov-sent-delta", sSt.delta_5d, sSt.delta_20d);

  const fmtCorr = (v) => (typeof v === "number" ? `${v >= 0 ? "+" : ""}${v.toFixed(2)}` : "--");
  const corrHint = (r) => {
    if (typeof r !== "number") return "";
    if (r <= -0.25) return "偏逆向";
    if (r >= 0.25) return "偏顺周期";
    return "弱相关";
  };
  if (statsEl) {
    statsEl.innerHTML = [
      `<span class="ov-trend-chip macro"><b>宏观温度</b> 5D ${fmtSigned(mSt.delta_5d, 1)} ｜ 20D ${fmtSigned(mSt.delta_20d, 1)} ｜ 区间分位 ${mSt.window_pct_rank ?? "--"}% ｜ 与${esc(bmName)}同期 r=${fmtCorr(mSt.corr_same_day)} · 领先20D r=${fmtCorr(mSt.corr_lead_20d)} ${corrHint(mSt.corr_lead_20d)}</span>`,
      `<span class="ov-trend-chip sent"><b>情绪温度</b> 5D ${fmtSigned(sSt.delta_5d, 1)} ｜ 20D ${fmtSigned(sSt.delta_20d, 1)} ｜ 区间分位 ${sSt.window_pct_rank ?? "--"}% ｜ 与${esc(bmName)}同期 r=${fmtCorr(sSt.corr_same_day)} · 领先20D r=${fmtCorr(sSt.corr_lead_20d)} ${corrHint(sSt.corr_lead_20d)}</span>`,
      `<span class="ov-trend-chip bm"><b>${esc(bmName)}</b> 区间涨跌 <b class="${(hist.benchmark?.window_return_pct ?? 0) >= 0 ? "c-up" : "c-down"}">${fmtSigned(hist.benchmark?.window_return_pct, 2, "%")}</b>（截至 ${esc(hist.as_of || "--")}）</span>`,
    ].join("");
  }
  if (footEl) {
    footEl.textContent = `左轴：双温度计得分（0–100，30 冰点 / 70 过热） ｜ 右轴：${bmName} 区间累计涨跌幅（%） ｜ 领先20D相关性 = 温度计[t] 与指数未来20日收益相关系数（严格无未来函数）。${hist.methodology || ""}`;
  }

  if (dates.length < 2) {
    wrap.innerHTML = '<div class="empty-state"><span>暂无足够的历史数据点绘制趋势图</span></div>';
    return;
  }

  const showMacro = $("#ov-trend-show-macro")?.checked !== false;
  const showSent = $("#ov-trend-show-sent")?.checked !== false;

  const W = 980;
  const H = 218;
  const padL = 44;
  const padR = 54;
  const padT = 16;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const n = dates.length;
  const xAt = (i) => padL + (n === 1 ? plotW / 2 : (i / (n - 1)) * plotW);
  const yScore = (v) => padT + (1 - Math.max(0, Math.min(100, v)) / 100) * plotH;

  const validBm = bmPct.filter((v) => typeof v === "number" && !Number.isNaN(v));
  let bmMin = validBm.length ? Math.min(0, ...validBm) : -5;
  let bmMax = validBm.length ? Math.max(0, ...validBm) : 5;
  if (bmMax - bmMin < 2) {
    bmMin -= 1.5;
    bmMax += 1.5;
  } else {
    const pad = (bmMax - bmMin) * 0.1;
    bmMin -= pad;
    bmMax += pad;
  }
  const yBm = (v) => padT + (1 - (v - bmMin) / (bmMax - bmMin)) * plotH;

  const buildPath = (arr, yFn) => {
    let d = "";
    let started = false;
    for (let i = 0; i < arr.length; i += 1) {
      const v = arr[i];
      if (typeof v !== "number" || Number.isNaN(v)) {
        started = false;
        continue;
      }
      const x = xAt(i).toFixed(1);
      const y = yFn(v).toFixed(1);
      d += started ? ` L${x},${y}` : `M${x},${y}`;
      started = true;
    }
    return d;
  };

  const bmPath = buildPath(bmPct, yBm);
  const macroPath = showMacro ? buildPath(macroArr, yScore) : "";
  const sentPath = showSent ? buildPath(sentArr, yScore) : "";

  // Area under benchmark curve for subtle visual depth
  let bmArea = "";
  const firstBmIdx = bmPct.findIndex((v) => typeof v === "number");
  let lastBmIdx = -1;
  for (let i = bmPct.length - 1; i >= 0; i -= 1) {
    if (typeof bmPct[i] === "number") { lastBmIdx = i; break; }
  }
  if (bmPath && firstBmIdx >= 0 && lastBmIdx > firstBmIdx) {
    const baseY = (padT + plotH).toFixed(1);
    bmArea = `${bmPath} L${xAt(lastBmIdx).toFixed(1)},${baseY} L${xAt(firstBmIdx).toFixed(1)},${baseY} Z`;
  }

  // Grid & axes labels
  const scoreTicks = [0, 30, 50, 70, 100];
  const gridLines = scoreTicks.map((t) => {
    const y = yScore(t).toFixed(1);
    const stroke = t === 30 ? "#86efac" : t === 70 ? "#fca5a5" : "#eef2f7";
    const dash = t === 30 || t === 70 ? 'stroke-dasharray="4 3"' : "";
    return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="${stroke}" stroke-width="1" ${dash} />
            <text x="${padL - 6}" y="${Number(y) + 3}" text-anchor="end" font-size="10" fill="#64748b">${t}</text>`;
  }).join("");

  const bmTicks = [bmMin, (bmMin + bmMax) / 2, bmMax];
  const rightTicks = bmTicks.map((v) => {
    const y = yBm(v).toFixed(1);
    return `<text x="${W - padR + 6}" y="${Number(y) + 3}" text-anchor="start" font-size="10" fill="#2563eb">${v >= 0 ? "+" : ""}${v.toFixed(1)}%</text>`;
  }).join("");

  const xLabelCount = Math.min(6, n);
  const xLabels = [];
  for (let k = 0; k < xLabelCount; k += 1) {
    const idx = Math.round((k / Math.max(1, xLabelCount - 1)) * (n - 1));
    const x = xAt(idx).toFixed(1);
    xLabels.push(`<text x="${x}" y="${H - 7}" text-anchor="middle" font-size="10" fill="#64748b">${esc(dates[idx].slice(5))}</text>`);
  }

  wrap.innerHTML = `
    <div class="ov-trend-tooltip" id="ov-trend-tooltip"></div>
    <svg class="ov-trend-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" id="ov-trend-svg">
      ${gridLines}
      ${rightTicks}
      ${xLabels.join("")}
      ${bmArea ? `<path d="${bmArea}" fill="rgba(37, 99, 235, 0.06)" />` : ""}
      ${bmPath ? `<path d="${bmPath}" fill="none" stroke="#2563eb" stroke-width="1.7" stroke-dasharray="4 2.5" />` : ""}
      ${macroPath ? `<path d="${macroPath}" fill="none" stroke="#0d9488" stroke-width="2.1" />` : ""}
      ${sentPath ? `<path d="${sentPath}" fill="none" stroke="#ea580c" stroke-width="2.1" />` : ""}
      <line id="ov-trend-cursor" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#475569" stroke-width="1" stroke-dasharray="3 2" visibility="hidden" />
      <rect id="ov-trend-hit" x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="transparent" style="cursor:crosshair;" />
    </svg>
  `;

  const svg = $("#ov-trend-svg");
  const hit = $("#ov-trend-hit");
  const cursor = $("#ov-trend-cursor");
  const tip = $("#ov-trend-tooltip");
  if (!svg || !hit || !cursor || !tip) return;

  hit.addEventListener("mousemove", (ev) => {
    const rect = svg.getBoundingClientRect();
    const relX = ((ev.clientX - rect.left) / rect.width) * W;
    const ratio = Math.max(0, Math.min(1, (relX - padL) / plotW));
    const idx = Math.round(ratio * (n - 1));
    const cx = xAt(idx);
    cursor.setAttribute("x1", cx.toFixed(1));
    cursor.setAttribute("x2", cx.toFixed(1));
    cursor.setAttribute("visibility", "visible");

    const mV = macroArr[idx];
    const sV = sentArr[idx];
    const bP = bmPct[idx];
    const bC = bmClose[idx];
    tip.innerHTML = [
      `<b>${esc(dates[idx])}</b>`,
      showMacro ? `<span style="color:#5eead4;">● 宏观温度：${mV != null ? `${mV} 分` : "--"}</span>` : "",
      showSent ? `<span style="color:#fdba74;">● 情绪温度：${sV != null ? `${sV} 分` : "--"}</span>` : "",
      `<span style="color:#93c5fd;">┄ ${esc(bmName)}：${bC != null ? bC : "--"}（${fmtSigned(bP, 2, "%")}）</span>`,
    ].filter(Boolean).join("<br>");
    tip.style.display = "block";
    const leftPct = (cx / W) * 100;
    if (leftPct > 62) {
      tip.style.left = "auto";
      tip.style.right = "14px";
    } else {
      tip.style.right = "auto";
      tip.style.left = "14px";
    }
  });
  hit.addEventListener("mouseleave", () => {
    cursor.setAttribute("visibility", "hidden");
    tip.style.display = "none";
  });
}

function renderOverviewNews(newsList) {
  $("#ov-news-count").textContent = newsList.length;
  $("#ov-news-list").innerHTML = newsList.length
    ? newsList.map((n) => `
        <div class="ov-news-item">
          <div class="ov-news-meta">
            <span><span class="tag">${esc(n.tag || "宏观")}</span>${esc(n.source || "")}</span>
            <span>${esc(n.time || "")}</span>
          </div>
          <div class="ov-news-title">${esc(n.title || "")}</div>
        </div>`).join("")
    : '<div class="empty-state"><span>暂无最新政策快讯（可点击刷新或通过右侧投喂箱贴入政策原文）</span></div>';
}

function renderOverviewBriefings(list) {
  const box = $("#ov-brief-list");
  if (!box) return;
  box.innerHTML = list.length
    ? list.map((b) => `
        <div class="ov-brief-item ${b.enabled ? "" : "disabled"}">
          <div class="ov-brief-top">
            <div>
              <label class="check" style="display:inline-flex;margin-right:6px;">
                <input type="checkbox" data-toggle-brief="${esc(b.id)}" ${b.enabled ? "checked" : ""}>
                <b>${esc(b.title)}</b>
              </label>
              <span class="tag">${esc(b.category)}</span>
            </div>
            <div>
              <small class="muted">${esc(b.source_date || "")} · ${b.char_count || 0}字</small>
              <button class="link-btn danger" data-del-brief="${esc(b.id)}">删除</button>
            </div>
          </div>
          <div class="ov-brief-excerpt">${esc(String(b.content_text || "").slice(0, 140))}${String(b.content_text || "").length > 140 ? "…" : ""}</div>
        </div>`).join("")
    : '<div class="empty-state"><span>还没有投喂外部研报资料</span><span>点击右上角「＋ 投喂研报/资料」上传 PDF/Word 或粘贴摘要，推演时会自动纳入交叉核验。</span></div>';

  $$("#ov-brief-list [data-toggle-brief]").forEach((chk) => {
    chk.onchange = async () => {
      try {
        const res = await api(`/api/briefings/${chk.dataset.toggleBrief}`, {
          method: "PUT",
          body: JSON.stringify({ enabled: chk.checked }),
        });
        if (state.overview) state.overview.briefings = res.briefings;
        renderOverviewBriefings(res.briefings);
        toast(chk.checked ? "已纳入全量推演上下文" : "已暂停纳入推演");
      } catch (err) {
        toast(err.message, true);
      }
    };
  });
  $$("#ov-brief-list [data-del-brief]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const res = await api(`/api/briefings/${btn.dataset.delBrief}`, { method:'DELETE' });
        if (state.overview) state.overview.briefings = res.briefings;
        renderOverviewBriefings(res.briefings);
        toast("已删除投喂资料");
      } catch (err) {
        toast(err.message, true);
      }
    };
  });
}

function renderOverviewCacheAudit(rs = {}) {
  const sumEl = $("#ov-cache-summary");
  const gridEl = $("#ov-cache-items");
  if (!sumEl || !gridEl) return;
  const items = Object.values(rs.items || {});
  const modeName = { smart: "智能分层", news_only: "仅刷新闻", force_all: "强制全量" }[rs.refresh_mode] || "智能分层";
  sumEl.textContent = `分层刷新审计（${modeName}）：复用 ${rs.reused_count ?? 0} 项 · 实时新拉 ${rs.fetched_count ?? 0} 项（点击展开明细）`;
  const badgeText = { fetched: "实时新拉", reused: "缓存复用", stale: "滞后降权", fallback: "回退缓存", missing: "缺失", offline: "离线" };
  gridEl.innerHTML = items.length
    ? items.map((it) => `
        <div class="ov-cache-item">
          <div class="ov-cache-item-head">
            <b>${esc(it.label || "--")} <small class="muted">${esc(it.tier || "")}</small></b>
            <span class="ov-audit-badge ${esc(it.status || "missing")}">${esc(badgeText[it.status] || it.status || "--")}</span>
          </div>
          <small class="muted">${esc(it.reason || "--")}${it.fetched_at ? ` · ${esc(formatReportTime(it.fetched_at))}` : ""}</small>
        </div>`).join("")
    : '<span class="muted">暂无明细</span>';
}

function renderLegacyReportDropdown(list = []) {
  const sel = $("#ov-legacy-report-history");
  if (!sel) return;
  sel.innerHTML = `<option value="">历史盘前/日报归档（${list.length}）</option>` +
    list.map((r) => `<option value="${esc(r.id)}">${esc(r.report_date || "")} · ${esc(r.title || "日报")}</option>`).join("");
}

function renderOverviewMarketRotation(rot = {}) {
  const ind = rot.industry || {};
  const ovs = rot.overseas || {};
  const geo = rot.geopolitics || {};
  if ($("#ov-rot-date")) {
    $("#ov-rot-date").textContent = ind.data_as_of
      ? `数据截至 ${ind.data_as_of} · 覆盖 ${ind.total_count || 0} 行业 · 公式 ${ind.formula_version || "rotation_v2_unified"}`
      : "暂无 55 行业缓存";
  }
  const renderRows = (rows) => rows.length
    ? rows.map((r) => {
        const chg = r.latest_change_pct;
        const chgNum = typeof chg === "number" ? chg : parseFloat(String(chg || "").replace("%", ""));
        const cls = Number.isFinite(chgNum) ? (chgNum > 0 ? "c-up" : chgNum < 0 ? "c-down" : "") : "";
        const chgTxt = chg == null ? "--" : (String(chg).includes("%") ? String(chg) : `${fmtSigned(chgNum, 2, "%")}`);
        const rs60 = r.rs_60d != null ? fmtSigned(r.rs_60d, 1, "%") : (r.return_60d != null ? fmtSigned(r.return_60d, 1, "%") : "--");
        const rs120 = r.rs_120d != null ? fmtSigned(r.rs_120d, 1, "%") : (r.return_120d != null ? fmtSigned(r.return_120d, 1, "%") : "--");
        const rsCls = typeof r.rs_60d === "number" ? (r.rs_60d > 0 ? "c-up" : r.rs_60d < 0 ? "c-down" : "") : "";
        const main60 = r.main_inflow_60d_yi != null ? `主${fmtSigned(r.main_inflow_60d_yi, 0, "亿")}` : "--";
        const etf60 = r.etf_flow_60d_yi != null ? ` / ETF${fmtSigned(r.etf_flow_60d_yi, 1, "亿")}` : "";
        const crowd = r.crowding_120d_pct != null ? `${Number(r.crowding_120d_pct).toFixed(0)}% ${r.crowding_label || ""}` : esc(r.conclusion || "--");
        return `<tr>
          <td>${esc(r.rank ?? "--")}</td>
          <td><b>${esc(r.industry || "--")}</b></td>
          <td>${r.total_score != null ? Number(r.total_score).toFixed(1) : "--"}</td>
          <td class="${rsCls}">${esc(rs60)} / ${esc(rs120)}</td>
          <td><small>${esc(main60)}${esc(etf60)}</small></td>
          <td><span class="tag">${esc(crowd)}</span></td>
          <td class="${cls}">${esc(chgTxt)}</td>
        </tr>`;
      }).join("")
    : '<tr><td colspan="7" class="muted">暂无数据，点击「智能补拉 19 批」或「一键全量推演」更新</td></tr>';
  if ($("#ov-rot-top-tbody")) $("#ov-rot-top-tbody").innerHTML = renderRows(ind.top || []);
  if ($("#ov-rot-bot-tbody")) $("#ov-rot-bot-tbody").innerHTML = renderRows(ind.bottom || []);

  if ($("#ov-ovs-date")) {
    const ovsAsOf = ovs.data_as_of || ovs.date || "";
    $("#ov-ovs-date").textContent = ovsAsOf ? `数据截至 ${ovsAsOf} · ${ovs.returned || 0} 项` : "暂无海外缓存";
  }
  if ($("#ov-ovs-tbody")) {
    const items = ovs.items || [];
    $("#ov-ovs-tbody").innerHTML = items.length
      ? items.map((it) => {
          const chg = it.change;
          const chgNum = parseFloat(String(chg || "").replace("%", ""));
          const cls = Number.isFinite(chgNum) ? (chgNum > 0 ? "c-up" : chgNum < 0 ? "c-down" : "") : "";
          return `<tr>
            <td><b>${esc(it.entity || "--")}</b></td>
            <td><small class="muted">${esc(it.date || "--")}</small></td>
            <td>${esc(it.close ?? "--")}</td>
            <td class="${cls}">${esc(chg ?? "--")}</td>
          </tr>`;
        }).join("")
      : '<tr><td colspan="4" class="muted">暂无海外映射数据</td></tr>';
  }

  if ($("#ov-geo-news-list")) {
    const headlines = geo.headlines || [];
    $("#ov-geo-news-list").innerHTML = headlines.length
      ? headlines.map((n) => `
          <div class="ov-news-item">
            <div class="ov-news-meta">
              <span><span class="tag">国际/地缘</span>${esc(n.source || "")}</span>
              <span>${esc(n.time || "")}</span>
            </div>
            <div class="ov-news-title">${esc(n.title || "")}</div>
          </div>`).join("")
      : '<div class="empty-state"><span>暂无国际政治新闻缓存，推演时会自动实时拉取</span></div>';
  }
}

function openOverviewDocInNewTab() {
  const doc = state.activeOverviewDoc;
  if (!doc || !doc.markdown) {
    toast("暂无可阅读的研判内容", true);
    return;
  }
  const win = window.open("", "_blank");
  if (!win) {
    openOverviewDocModal();
    toast("浏览器拦截了新标签页，已自动在当前页弹窗打开");
    return;
  }
  const renderedHtml = markdown(doc.markdown);
  const rawJson = JSON.stringify(doc.markdown).replace(/</g, "\\u003c");
  const titleText = doc.title || "椒盐研究 · 统一综合研判";
  const metaText = doc.meta || "";
  win.document.open();
  win.document.write(`<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>${esc(titleText)}</title>
  <style>
    :root { --bg:#f4f6fa; --card:#ffffff; --text:#1e293b; --muted:#64748b; --border:#e2e8f0; --primary:#2563eb; }
    * { box-sizing:border-box; }
    body { margin:0; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; line-height:1.78; }
    .topbar { position:sticky; top:0; z-index:10; background:rgba(255,255,255,.94); backdrop-filter:blur(8px); border-bottom:1px solid var(--border); padding:12px 24px; display:flex; align-items:center; justify-content:space-between; gap:12px; }
    .topbar h1 { margin:0; font-size:16px; color:#0f172a; }
    .topbar small { color:var(--muted); font-size:12px; display:block; margin-top:2px; }
    .tools { display:flex; gap:8px; flex-wrap:wrap; }
    button { cursor:pointer; border:1px solid var(--border); background:#fff; color:var(--text); border-radius:7px; padding:6px 12px; font-size:12.5px; font-weight:600; }
    button.primary { background:var(--primary); border-color:var(--primary); color:#fff; }
    .wrap { max-width:920px; margin:24px auto 64px; background:var(--card); border:1px solid var(--border); border-radius:12px; padding:28px 36px 40px; box-shadow:0 8px 30px rgba(15,23,42,.05); }
    .notice { margin:0 0 20px; padding:10px 14px; border-radius:8px; background:#fffbeb; border:1px solid #fde68a; color:#92400e; font-size:13px; }
    article h1,article h2,article h3 { color:#0f172a; margin-top:24px; margin-bottom:10px; }
    article h2 { font-size:18px; border-bottom:1px solid var(--border); padding-bottom:6px; }
    article h3 { font-size:15.5px; }
    article p,article li { font-size:14.5px; }
    article blockquote { margin:12px 0; padding:10px 14px; background:#f8fafc; border-left:3px solid var(--primary); color:#334155; border-radius:0 6px 6px 0; }
    article .table-wrap { overflow-x:auto; margin:14px 0; }
    article table { width:100%; border-collapse:collapse; font-size:13px; font-variant-numeric:tabular-nums; }
    article th,article td { border:1px solid var(--border); padding:8px 10px; text-align:left; }
    article th { background:#f8fafc; font-weight:700; color:#0f172a; }
    article code { background:#f1f5f9; padding:1px 5px; border-radius:4px; font-size:12.5px; }
    @media print { .topbar { display:none; } body { background:#fff; } .wrap { box-shadow:none; border:none; margin:0; max-width:100%; padding:0; } }
  </style>
</head>
<body>
  <header class="topbar">
    <div><h1>${esc(titleText)}</h1><small>${esc(metaText)}</small></div>
    <div class="tools">
      <button class="primary" id="btn-copy">复制 Markdown</button>
      <button onclick="window.print()">打印 / 存为 PDF</button>
      <button onclick="window.close()">关闭窗口</button>
    </div>
  </header>
  <main class="wrap">
    <div class="notice"><b>口径提醒：</b>本每日综合研判主要反映资金面（ETF 20/60/120 日申赎、板块资金流与 120 日拥挤度）及市场动量状态，<b>不代表行业长期基本面改善或估值低估</b>；具体标的配置请结合「行业研究」与「个股研究」综合判断。</div>
    <article>${renderedHtml}</article>
  </main>
  <script>
    const RAW_MD = ${rawJson};
    document.getElementById("btn-copy").onclick = async () => {
      try { await navigator.clipboard.writeText(RAW_MD); document.getElementById("btn-copy").textContent = "已复制 ✓"; }
      catch (e) { alert("复制失败，请手动选中复制"); }
    };
  <\/script>
</body>
</html>`);
  win.document.close();
}

function openOverviewDocModal() {
  const doc = state.activeOverviewDoc;
  if (!doc || !doc.markdown) return;
  const modal = $("#ov-synth-modal");
  if (!modal) return;
  if ($("#ov-modal-title")) $("#ov-modal-title").textContent = doc.title || "椒盐研究 · 统一综合研判";
  if ($("#ov-modal-meta")) $("#ov-modal-meta").textContent = doc.meta || "";
  if ($("#ov-modal-body")) $("#ov-modal-body").innerHTML = markdown(doc.markdown);
  modal.hidden = false;
  document.body.style.overflow = "hidden";
}

function closeOverviewDocModal() {
  const modal = $("#ov-synth-modal");
  if (!modal) return;
  modal.hidden = true;
  document.body.style.overflow = "";
}

function setOverviewPreviewDoc({ title, meta, markdownText }) {
  state.activeOverviewDoc = { title, meta, markdown: markdownText || "" };
  const hasDoc = Boolean(markdownText);
  if ($("#ov-open-synth-page")) $("#ov-open-synth-page").hidden = !hasDoc;
  if ($("#ov-open-synth-modal")) $("#ov-open-synth-modal").hidden = !hasDoc;
  if ($("#ov-synth-fade")) $("#ov-synth-fade").hidden = !hasDoc;
  $("#ov-synth-body").innerHTML = hasDoc ? markdown(markdownText) : "";
}

function renderOverviewSynthesis(synth) {
  if (!synth) return;
  state.activeSynthMarkdown = synth.summary_markdown || "";
  if ($("#ov-copy-synth")) $("#ov-copy-synth").hidden = !state.activeSynthMarkdown;
  if ($("#copy-report")) $("#copy-report").hidden = true;
  if ($("#delete-report")) {
    $("#delete-report").hidden = true;
    $("#delete-report").dataset.reportId = "";
  }
  if ($("#ov-legacy-report-history")) $("#ov-legacy-report-history").value = "";
  const timeStr = formatReportTime(synth.generated_at || synth.created_at || "");
  const modelStr = synth.model_name || synth.profile_id || "";
  setOverviewPreviewDoc({
    title: "椒盐研究 · 统一综合研判结论",
    meta: `生成时间：${timeStr} ｜ 模型：${modelStr || "--"}${synth.user_focus ? ` ｜ 关注点：${synth.user_focus}` : ""}`,
    markdownText: state.activeSynthMarkdown,
  });
}

async function openLegacyReportInOverview(id) {
  if (!id) return;
  try {
    const report = await api(`/api/reports/${id}`);
    state.activeReport = Number(id);
    state.activeReportMarkdown = report.markdown_content || "";
    if ($("#ov-copy-synth")) $("#ov-copy-synth").hidden = true;
    if ($("#copy-report")) $("#copy-report").hidden = !state.activeReportMarkdown;
    if ($("#delete-report")) {
      $("#delete-report").hidden = false;
      $("#delete-report").dataset.reportId = String(id);
    }
    const metaBanner = `> [!NOTE] 历史归档报告：${report.title || "日报"} ｜ 日期 ${report.report_date || "--"} ｜ 数据截至 ${report.data_as_of || "--"}\n\n`;
    setOverviewPreviewDoc({
      title: report.title || "历史归档盘前/日报",
      meta: `报告日期：${report.report_date || "--"} ｜ 数据截至：${report.data_as_of || "--"}`,
      markdownText: metaBanner + state.activeReportMarkdown,
    });
  } catch (error) {
    toast(error.message, true);
  }
}

function renderOverviewCatalysts(list) {
  $("#ov-cat-list").innerHTML = list.length
    ? list.map((c) => `
        <div class="ov-cat-item ${esc(c.impact || "neutral")} ${c.status === "done" ? "done" : ""}">
          <div class="ov-cat-top">
            <div>
              <span class="ov-cat-date">${esc(c.event_date)}</span>
              <span class="tag">${esc(c.category)}</span>
              ${c.stock_name ? `<b>${esc(c.stock_name)}</b> <small class="muted">${esc(c.stock_code)}</small>` : ""}
            </div>
            <div>
              <button class="link-btn" data-toggle-cat="${esc(c.id)}" data-status="${c.status === "done" ? "pending" : "done"}">${c.status === "done" ? "恢复待办" : "标为已验证"}</button>
              <button class="link-btn danger" data-del-cat="${esc(c.id)}">删除</button>
            </div>
          </div>
          <div class="ov-cat-title">${esc(c.title)}</div>
          ${c.verification_note ? `<div class="ov-cat-note">核验要点：${esc(c.verification_note)}</div>` : ""}
        </div>`).join("")
    : '<div class="empty-state"><span>暂无催化剂节点，点击右上角「＋ 新增节点」录入财报、解禁或临床窗口。</span></div>';

  $$("#ov-cat-list [data-toggle-cat]").forEach((btn) => {
    btn.onclick = async () => {
      const target = list.find((item) => item.id === btn.dataset.toggleCat);
      if (!target) return;
      try {
        const res = await api(`/api/catalysts/${target.id}`, {
          method: "PUT",
          body: JSON.stringify({ ...target, status: btn.dataset.status }),
        });
        if (state.overview) state.overview.catalysts = res.catalysts;
        renderOverviewCatalysts(res.catalysts);
        toast("催化节点状态已更新");
      } catch (err) {
        toast(err.message, true);
      }
    };
  });
  $$("#ov-cat-list [data-del-cat]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const res = await api(`/api/catalysts/${btn.dataset.delCat}`, { method:'DELETE' });
        if (state.overview) state.overview.catalysts = res.catalysts;
        renderOverviewCatalysts(res.catalysts);
        toast("已删除催化节点");
      } catch (err) {
        toast(err.message, true);
      }
    };
  });
}

function renderOverviewPortfolio(portfolio) {
  const items = portfolio.items || [];
  $("#ov-weight-summary").textContent = `合计目标权重 ${Number(portfolio.total_weight_pct || 0).toFixed(1)}%`;

  const warnings = portfolio.risk_warnings || [];
  const riskEl = $("#ov-risk-strip");
  if (warnings.length) {
    riskEl.hidden = false;
    riskEl.textContent = `组合风控提醒：${warnings.join("；")}`;
  } else {
    riskEl.hidden = true;
  }

  const roles = portfolio.role_breakdown || {};
  $("#ov-role-pills").innerHTML = Object.entries(roles).map(([role, w]) => {
    const cls = role.includes("底仓") ? "core" : role.includes("进攻") ? "attack" : role.includes("卫星") ? "option" : "";
    return `<span class="role-pill ${cls}">${esc(role)}：${Number(w).toFixed(0)}%</span>`;
  }).join("") || '<span class="muted">暂无角色分布</span>';

  const quantMap = state.watchlistQuant || {};
  const renderWlQuantCell = (code) => {
    const q = quantMap[code];
    if (!q) return '<span class="muted">点击右上「⚡ 一键量化排雷」</span>';
    if (!q.available) return '<span class="quant-pill muted">非A股/暂不支持</span>';
    const pills = [];
    if (q.pe_ttm != null) {
      const p5 = q.pe_5y_pct != null ? q.pe_5y_pct : q.pe_3y_pct;
      const cls = p5 != null ? (p5 <= 35 ? "ok" : p5 >= 75 ? "danger" : "muted") : "muted";
      pills.push(`<span class="quant-pill ${cls}">PE ${Number(q.pe_ttm).toFixed(1)}x${p5 != null ? ` (${Number(p5).toFixed(0)}%分位)` : ""}</span>`);
    }
    if (q.eps_revision_pct != null) {
      const cls = q.eps_revision_pct >= 2 ? "ok" : q.eps_revision_pct <= -2 ? "danger" : "muted";
      pills.push(`<span class="quant-pill ${cls}">预期 ${fmtSigned(q.eps_revision_pct, 1, "%")}</span>`);
    }
    if (q.upcoming_unlocks_count > 0) {
      const fr = q.upcoming_unlock_free_ratio_pct ? `流通${Number(q.upcoming_unlock_free_ratio_pct).toFixed(1)}%` : "";
      pills.push(`<span class="quant-pill danger">⚠ 120D解禁 ${fr} ¥${Number(q.upcoming_unlock_market_cap_yi || 0).toFixed(0)}亿</span>`);
    } else {
      pills.push('<span class="quant-pill ok">120D无解禁</span>');
    }
    return `<div>${pills.join("")}</div><small class="muted">${esc(q.holder_trend || "")}</small>`;
  };

  $("#ov-wl-tbody").innerHTML = items.length
    ? items.map((item) => {
        const repBtn = item.latest_report_id
          ? `<button class="link-btn" data-open-stock="${esc(item.latest_report_id)}">深度报告(${esc(item.latest_report_date)})</button>`
          : '<span class="muted">暂无报告</span>';
        return `<tr>
          <td><b>${esc(item.stock_name)}</b><br><small class="muted">${esc(item.stock_code)}</small></td>
          <td><span class="tag">${esc(item.portfolio_role)}</span></td>
          <td><b>${Number(item.target_weight_pct || 0).toFixed(0)}%</b></td>
          <td>${esc(item.factor_tag || "--")}</td>
          <td>${renderWlQuantCell(item.stock_code)}</td>
          <td><div>${esc(item.core_thesis || "--")}</div><small class="muted">${esc(item.valuation_zone || "")}</small></td>
          <td><span class="c-up">${esc(item.invalidation_line || "--")}</span></td>
          <td>${repBtn}<button class="link-btn danger" data-del-wl="${esc(item.id)}">移除</button></td>
        </tr>`;
      }).join("")
    : '<tr><td colspan="8" class="muted">暂无观察池标的，点击右上角「＋ 添加/更新标的」建立组合体检台账。</td></tr>';

  $$("#ov-wl-tbody [data-open-stock]").forEach((btn) => {
    btn.onclick = async () => {
      await openStockReport(btn.dataset.openStock);
      switchView("stocks");
    };
  });
  $$("#ov-wl-tbody [data-del-wl]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        await api(`/api/watchlist/${btn.dataset.delWl}`, { method:'DELETE' });
        await loadOverview(false);
        toast("已从观察池移除");
      } catch (err) {
        toast(err.message, true);
      }
    };
  });
}

async function runWatchlistQuantCheck() {
  const btn = $("#ov-wl-quant-check");
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = "排雷体检中…";
  try {
    const res = await api("/api/watchlist/quant-check", { method: "POST", body: JSON.stringify({}) });
    state.watchlistQuant = res.results || {};
    if (state.overview) {
      renderOverviewWatchlist(state.overview.portfolio || {}, state.overview.watchlist || []);
    }
    toast(`已完成 ${res.count || 0} 只标的 60–120 日量化排雷`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "⚡ 一键量化排雷";
  }
}

async function runStockQuickQuantCheck() {
  const code = ($("#stock-code")?.value || "").trim();
  if (!code) return toast("请先在左侧输入 A 股代码（如 300308 / 688825）", true);
  const btn = $("#stock-quick-check");
  const card = $("#stock-quant-card");
  if (!btn || !card) return;
  btn.disabled = true;
  btn.textContent = "正在并发体检估值分位/解禁/同业…";
  card.hidden = false;
  card.innerHTML = '<div class="muted">正在拉取 5 年无未来函数日频估值、90 日一致预期、未来 120 日限售解禁与同赛道可比公司…</div>';
  try {
    const [qa, pc] = await Promise.all([
      api(`/api/stocks/quant-anchors?code=${encodeURIComponent(code)}`),
      api(`/api/stocks/peer-comp?code=${encodeURIComponent(code)}`),
    ]);
    const vp = qa.valuation_percentiles || {};
    const ph = vp.price_horizon || {};
    const er = qa.eps_revision_90d || {};
    const ch = qa.chip_and_supply_120d || {};
    const m60 = ch.margin_60d || {};
    const p5 = (vp.pe_ttm_5y || {}).percentile;
    const p3 = (vp.pe_ttm_3y || {}).percentile;
    const alerts = ch.risk_alerts || [];
    const unlockCount = (ch.upcoming_unlocks_120d || []).length;
    const unlockCls = unlockCount > 0 ? "danger" : "ok";
    const unlockTxt = unlockCount > 0
      ? `⚠ ${unlockCount} 笔 · 流通${Number(ch.upcoming_unlock_free_ratio_pct || 0).toFixed(1)}% / ¥${Number(ch.upcoming_unlock_market_cap_yi || 0).toFixed(1)}亿`
      : "未来 120 交易日无解禁";
    const peers = pc.peers || [];
    const peerTable = peers.length
      ? `<div class="ov-subhead" style="margin-top:8px;">同赛道可比矩阵（${esc(pc.industry_name || "--")} · 同业中位 PE ${pc.peer_median?.pe_ttm ?? "--"}x · 标的相对中位 ${fmtSigned(pc.target_relative?.pe_vs_peer_median_pct, 1, "%")}）</div>
         <div class="table-wrap"><table class="ov-table compact">
           <thead><tr><th>公司</th><th>现价</th><th>PE-TTM</th><th>60D涨跌</th><th>营收同比</th><th>净利同比</th><th>毛利率</th><th>ROE</th><th>净现比</th></tr></thead>
           <tbody>${peers.map((p) => `<tr${p.is_target ? ' style="background:#eff6ff;font-weight:600;"' : ""}>
             <td>${esc(p.name)} <small class="muted">${esc(p.code)}</small></td>
             <td>${p.close != null ? Number(p.close).toFixed(2) : "--"}</td>
             <td>${p.pe_ttm != null ? Number(p.pe_ttm).toFixed(1) + "x" : "--"}</td>
             <td>${fmtSigned(p.return_60d, 1, "%")}</td>
             <td>${fmtSigned(p.revenue_yoy_pct, 1, "%")}</td>
             <td>${fmtSigned(p.profit_yoy_pct, 1, "%")}</td>
             <td>${p.gross_margin_pct != null ? Number(p.gross_margin_pct).toFixed(1) + "%" : "--"}</td>
             <td>${p.roe_pct != null ? Number(p.roe_pct).toFixed(1) + "%" : "--"}</td>
             <td>${p.ocf_to_profit != null ? Number(p.ocf_to_profit).toFixed(2) + "x" : "--"}</td>
           </tr>`).join("")}</tbody>
         </table></div>`
      : "";
    card.innerHTML = `
      <div class="panel-head" style="margin-bottom:4px;">
        <div><span class="eyebrow">60-120D QUANT ANCHORS · ${esc(qa.stock_code || code)}</span><h3 style="margin:2px 0;font-size:15px;">即时量化体检（截至 ${esc(qa.as_of_date || "--")} · 现价 ¥${vp.latest_close ?? "--"}）</h3></div>
        <button class="button secondary mini" id="stock-quant-close">收起</button>
      </div>
      <div class="quant-kpi-grid">
        <div class="quant-kpi">
          <small>无未来函数 PE-TTM（3Y / 5Y 分位）</small>
          <b>${vp.current_pe_ttm != null ? Number(vp.current_pe_ttm).toFixed(2) + "x" : "--"}</b>
          <small>${p3 != null ? `3Y ${p3}%` : "--"} · ${p5 != null ? `5Y ${p5}%` : "--"} · PB ${vp.current_pb ?? "--"}</small>
        </div>
        <div class="quant-kpi">
          <small>90 日卖方一致预期修正</small>
          <b>${esc(er.revision_label || "覆盖不足")}</b>
          <small>今年 EPS ${er.this_year_eps_recent_90d ?? "--"} · 明年 ${er.next_year_eps_recent_90d ?? "--"}（${er.recent_90d_orgs || 0}家）</small>
        </div>
        <div class="quant-kpi">
          <small>未来 120 日限售股解禁排雷</small>
          <b><span class="quant-pill ${unlockCls}">${esc(unlockTxt)}</span></b>
          <small>60D涨跌 ${fmtSigned(ph.return_60d, 1, "%")} · 距120D高点 ${fmtSigned(ph.drawdown_from_120d_high_pct, 1, "%")}</small>
        </div>
        <div class="quant-kpi">
          <small>筹码与 60 日融资余额</small>
          <b>${esc(ch.risk_level || "--")}</b>
          <small>${esc(ch.holder_trend || "--")}${m60.available ? ` · 融资60D ${fmtSigned(m60.change_60d_pct, 1, "%")}(${m60.percentile_60d}%分位)` : ""}</small>
        </div>
      </div>
      ${alerts.length ? `<div class="ov-scope-notice" style="background:#fef2f2;border-color:#fecaca;color:#991b1b;"><b>排雷预警：</b>${alerts.map((a) => esc(a)).join("；")}</div>` : ""}
      ${peerTable}
    `;
    if ($("#stock-quant-close")) $("#stock-quant-close").onclick = () => { card.hidden = true; };
  } catch (err) {
    card.innerHTML = `<div class="muted">体检失败：${esc(err.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "⚡ 60–120 日量化体检 & 同业对比（秒出）";
  }
}

async function refreshStockReportTracking(e) {
  if (e) e.stopPropagation();
  const btn = $("#stock-tracking-refresh");
  const tbody = $("#stock-tracking-tbody");
  if (!btn || !tbody) return;
  btn.disabled = true;
  btn.textContent = "验真计算中…";
  try {
    const res = await api("/api/reports/tracking/refresh", { method: "POST", body: JSON.stringify({}) });
    const items = res.items || [];
    tbody.innerHTML = items.length
      ? items.map((it) => `<tr>
          <td><b>${esc(it.subject_name)}</b> <small class="muted">${esc(it.subject_code)}</small></td>
          <td>${esc(it.baseline_date || "--")}</td>
          <td>${it.baseline_price != null ? Number(it.baseline_price).toFixed(2) : "--"}</td>
          <td>${fmtSigned(it.ret_20d, 1, "%")}</td>
          <td>${fmtSigned(it.ret_60d, 1, "%")}${it.excess_60d != null ? ` <small class="muted">(超额${fmtSigned(it.excess_60d, 1, "%")})</small>` : ""}</td>
          <td>${fmtSigned(it.ret_120d, 1, "%")}${it.excess_120d != null ? ` <small class="muted">(超额${fmtSigned(it.excess_120d, 1, "%")})</small>` : ""}</td>
          <td>${fmtSigned(it.max_drawdown_120d, 1, "%")}</td>
          <td><span class="tag">${esc(it.status || "--")}</span></td>
        </tr>`).join("")
      : '<tr><td colspan="8" class="muted">暂无可追踪的历史个股报告</td></tr>';
    if ($("#stock-tracking-panel")) $("#stock-tracking-panel").open = true;
    toast(`已更新 ${res.updated || 0} 份历史报告 60D/120D 事后验真`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新验真";
  }
}

async function synthesizeOverview() {
  const profileId = $("#ov-profile").value;
  const focus = $("#ov-focus").value.trim();
  const refreshMode = $("#ov-refresh-mode")?.value || "smart";
  const btn = $("#ov-synthesize");
  const statusEl = $("#ov-run-status");
  if (!profileId) return toast("请选择推演模型", true);
  btn.disabled = true;
  btn.textContent = "启动全量推演中…";
  if (statusEl) {
    statusEl.hidden = false;
    statusEl.textContent = "正在提交分层全量推演流水线…";
  }
  try {
    const run = await api("/api/overview/full-run", {
      method: "POST",
      body: JSON.stringify({ profile_id: profileId, focus, refresh_mode: refreshMode }),
    });
    const startedAt = Date.now();
    while (true) {
      const current = await api(`/api/overview/full-runs/${run.id}`);
      const elapsed = formatDuration(Math.round((Date.now() - startedAt) / 1000));
      const label = `${current.stage_label || "执行中"}（已用 ${elapsed}）`;
      btn.textContent = `${current.step_index}/${current.step_total} 推演中…`;
      if (statusEl) statusEl.textContent = label;
      if (current.status === "completed") {
        await loadOverview(false);
        await refreshPipeline(true);
        const warnTxt = (current.warnings || []).length ? `（提示：${current.warnings.join("；")}）` : "";
        if (statusEl) statusEl.textContent = `${current.stage_label || "全量推演已完成"}（耗时 ${elapsed}）${warnTxt}`;
        toast("统一综合研判已生成并归档");
        break;
      }
      if (current.status === "failed") {
        throw new Error(current.error_message || "全量推演失败");
      }
      await new Promise((resolve) => setTimeout(resolve, 1200));
    }
  } catch (error) {
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.textContent = `推演未完成：${error.message}`;
    }
    toast(error.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "⚡ 一键全量推演";
  }
}

function hasActivePipelineJob() {
  const jobs = state.pipeline?.jobs || [];
  return jobs.some((job) => ["queued", "running", "cancelling"].includes(job.status));
}

function renderPipeline() {
  const idx = state.pipeline.indexes_batches || { completed: 0, total: 1, stale: 0 };
  const industry = state.pipeline.industry_batches || { completed: 0, total: 11, stale: 0 };
  const overseas = state.pipeline.overseas_batches || { completed: 0, total: 6, stale: 0 };
  const geopolitics = state.pipeline.geopolitics_batches || { completed: 0, total: 1, stale: 0 };
  const jobs = state.pipeline.jobs || [];
  const active = jobs.find((job) => ["queued", "running", "cancelling"].includes(job.status));
  const industryWindow = industry.window_start ? formatReportTime(industry.window_start) : "未建立窗口";
  const overseasWindow = overseas.window_start ? formatReportTime(overseas.window_start) : "未建立窗口";

  if ($("#industry-progress")) $("#industry-progress").textContent = `${industry.completed} / ${industry.total}`;
  if ($("#overseas-progress")) $("#overseas-progress").textContent = `${overseas.completed} / ${overseas.total}`;
  if ($("#industry-bar")) $("#industry-bar").style.width = `${Math.min(100, industry.total ? (industry.completed / industry.total) * 100 : 0)}%`;
  if ($("#overseas-bar")) $("#overseas-bar").style.width = `${Math.min(100, overseas.total ? (overseas.completed / overseas.total) * 100 : 0)}%`;
  if ($("#pipeline-note")) {
    $("#pipeline-note").textContent = active
      ? "本机 Python 正在分批采集（已缓存有效批次自动跳过）"
      : `指数 ${idx.completed}/${idx.total}｜行业窗口 ${industryWindow}，过期 ${industry.stale || 0} 批｜海外窗口 ${overseasWindow}，过期 ${overseas.stale || 0} 批｜国际新闻 ${geopolitics.completed}/${geopolitics.total}`;
  }
  if ($("#job-status")) {
    $("#job-status").textContent = active
      ? `${active.job_type === "industry" ? "行业" : active.job_type === "overseas" ? "海外" : active.job_type === "premarket" ? "全市场总控" : active.job_type === "indexes" ? "指数" : "新闻"} · ${active.message} · ${active.completed_batches}/${active.total_batches}`
      : `当前窗口待命 · 指数 ${idx.completed}/${idx.total} · 行业 ${industry.completed}/${industry.total} · 海外 ${overseas.completed}/${overseas.total} · 新闻 ${geopolitics.completed}/${geopolitics.total}`;
  }

  const pill = $("#topbar-pipeline-pill");
  if (pill) {
    pill.classList.toggle("running", !!active);
    pill.textContent = active
      ? `采集中 ${active.completed_batches}/${active.total_batches}`
      : `行业 ${industry.completed}/${industry.total} · 海外 ${overseas.completed}/${overseas.total}`;
  }

  if ($("#generate-report")) $("#generate-report").disabled = !!active;
  if ($("#run-premarket")) $("#run-premarket").disabled = !!active;
  if ($("#run-indexes")) $("#run-indexes").disabled = !!active;
  if ($("#run-industry")) $("#run-industry").disabled = !!active;
  if ($("#run-overseas")) $("#run-overseas").disabled = !!active;
  if ($("#stop-job")) {
    $("#stop-job").hidden = !active;
    $("#stop-job").dataset.jobId = active?.id || "";
  }
}

function renderDataSource() {
  const ready = !!state.datasources?.eastmoney?.key_present;
  $("#eastmoney-key-status").textContent = ready ? "已保存在 Keychain" : "尚未配置密钥";
  $("#eastmoney-key-status").classList.toggle("ready", ready);
  $("#delete-eastmoney-key").style.visibility = ready ? "visible" : "hidden";
}

async function refreshPipeline(force = false) {
  if (document.hidden && !force) return;
  const now = Date.now();
  const minInterval = hasActivePipelineJob() ? 2000 : 12000;
  if (!force && now - state.lastPipelinePollAt < minInterval) return;
  state.lastPipelinePollAt = now;
  try {
    const data = await api("/api/pipeline");
    state.pipeline = data.pipeline || state.pipeline;
    state.datasources = data.datasources || state.datasources;
    renderPipeline();
    renderDataSource();
  } catch (error) {
    if (force) toast(error.message, true);
  }
}

async function startJob(jobType) {
  const refreshMode = $("#ov-refresh-mode")?.value || "smart";
  try {
    await api("/api/jobs/start", {
      method: "POST",
      body: JSON.stringify({ job_type: jobType, refresh_mode: refreshMode, force: refreshMode === "force_all" }),
    });
    await refreshPipeline(true);
    toast(`${jobType === "premarket" ? "全市场 19 批分层更新" : jobType === "indexes" ? "指数" : jobType === "industry" ? "行业" : "海外"}后台任务已启动`);
  } catch (error) {
    toast(error.message, true);
  }
}

async function stopJob() {
  const id = $("#stop-job").dataset.jobId;
  if (!id) return;
  try {
    await api(`/api/jobs/${id}/cancel`, { method: "POST", body: "{}" });
    await refreshPipeline(true);
    toast("停止请求已提交，将在当前批次结束后生效");
  } catch (error) {
    toast(error.message, true);
  }
}

async function saveEastmoneyKey() {
  const key = $("#eastmoney-key").value.trim();
  if (!key) return toast("请输入东方财富 API Key", true);
  try {
    await api("/api/datasources/eastmoney/key", { method: "POST", body: JSON.stringify({ api_key: key }) });
    $("#eastmoney-key").value = "";
    state.datasources.eastmoney = { key_present: true };
    renderDataSource();
    toast("数据密钥已保存到 Keychain");
  } catch (error) {
    toast(error.message, true);
  }
}

async function deleteEastmoneyKey() {
  try {
    await api("/api/datasources/eastmoney/key", { method:'DELETE' });
    state.datasources.eastmoney = { key_present: false };
    renderDataSource();
    toast("数据密钥已从 Keychain 删除");
  } catch (error) {
    toast(error.message, true);
  }
}

function renderReports() {
  renderLegacyReportDropdown(state.reports || []);
  if (!$("#report-list")) return;
  const q = ($("#report-search")?.value || "").trim().toLowerCase();
  const frequency = $("#report-frequency")?.value || "";
  const list = state.reports.filter((report) => {
    const haystack = [report.title, report.report_date, report.source, report.analysis_mode, report.summary].join(" ").toLowerCase();
    return (!q || haystack.includes(q)) && (!frequency || report.frequency === frequency);
  });
  if ($("#report-count")) $("#report-count").textContent = list.length;
  $("#report-list").innerHTML = list.map((report) => `
    <div class="report-item ${state.activeReport === report.id ? "active" : ""}" data-id="${report.id}">
      <div class="date">${esc(formatReportTime(report.generated_at || report.report_date))}</div>
      <h3>${esc(report.title)}</h3>
      <div class="meta"><span>${report.frequency === "daily" ? "日报" : "周报"}</span><span>${esc(report.source)}</span>${report.analysis_mode ? `<span>${esc(report.analysis_mode)}</span>` : ""}</div>
    </div>`).join("") || '<div class="empty-state"><span>没有匹配报告</span></div>';
  $$("#report-list .report-item").forEach((item) => {
    item.onclick = () => openReport(Number(item.dataset.id));
  });
}

async function openReport(id) {
  if (!$("#report-markdown")) return openLegacyReportInOverview(id);
  try {
    const report = await api(`/api/reports/${id}`);
    state.activeReport = id;
    state.activeReportMarkdown = report.markdown_content || "";
    renderReports();
    $("#report-meta-info").innerHTML = `<b>${esc(formatReportTime(report.generated_at || report.report_date))}</b><span>${esc(report.frequency === "daily" ? "日报" : report.frequency === "weekly" ? "周报" : report.frequency)}</span><span>${esc(report.source)}</span><span>数据截至 ${esc(report.data_as_of || "未标注")}</span>`;
    $("#copy-report").hidden = false;
    $("#delete-report").hidden = false;
    $("#delete-report").dataset.reportId = id;
    $("#report-markdown").innerHTML = markdown(report.markdown_content);
  } catch (error) {
    toast(error.message, true);
  }
}

function clearReport() {
  state.activeReport = null;
  state.activeReportMarkdown = "";
  renderReports();
  $("#report-meta-info").innerHTML = "<span>请选择一份报告</span>";
  $("#copy-report").hidden = true;
  $("#delete-report").hidden = true;
  $("#delete-report").dataset.reportId = "";
  $("#report-markdown").innerHTML = '<div class="empty-state"><b>报告会在这里展开</b><span>生成新的盘前推演，或从历史列表选择一份报告。</span></div>';
}

async function generateReport() {
  const profile = $("#report-profile").value;
  const button = $("#generate-report");
  if (!profile) return toast("请选择盘前推演模型", true);
  button.disabled = true;
  button.textContent = "生成中…";
  try {
    const run = await startFreshResearch("premarket", { profile_id: profile, research_mode: "standard" }, button);
    state.reports = await api("/api/reports");
    state.settings.report_profile_id = profile;
    renderReports();
    await openReport(Number(run.report_id));
    toast(run.status === "completed_with_gaps" ? "盘前推演已生成，部分数据缺口已在报告中标注" : "盘前推演已生成并保存");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "重新采集并生成盘前推演";
  }
}

async function deleteReport() {
  const id = Number($("#delete-report")?.dataset.reportId);
  if (!id) return;
  if (!window.confirm("删除后报告将移入本地回收目录，确定继续吗？")) return;
  try {
    const result = await api(`/api/reports/${id}`, { method:'DELETE' });
    state.reports = result.reports;
    renderReports();
    if (state.overview?.syntheses?.length) {
      renderOverviewSynthesis(state.overview.syntheses[0]);
    } else if (state.reports.length) {
      await openLegacyReportInOverview(state.reports[0].id);
    }
    toast("报告已移入本地回收目录");
  } catch (error) {
    toast(error.message, true);
  }
}

function renderStockReports() {
  const q = ($("#stock-search")?.value || "").trim().toLowerCase();
  const list = (state.stock_reports || []).filter((report) => {
    if (!q) return true;
    return `${report.stock_name || ""} ${report.stock_code || ""} ${report.model_name || ""}`.toLowerCase().includes(q);
  });
  $("#stock-report-count").textContent = list.length;
  $("#stock-report-list").innerHTML = list.map((report) => {
    const reportChars = Number(report.report_chars || 0);
    const maybeIncomplete = reportChars > 0 && reportChars < 4000;
    const warnings = Array.isArray(report.quality_warnings) ? report.quality_warnings : [];
    const quality = maybeIncomplete ? '<span class="warn">可能不完整</span>' : "";
    const warning = warnings.length ? `<span class="warn">${esc(warnings[0])}</span>` : quality;
    return `
      <div class="report-item ${state.activeStockReport === report.id ? "active" : ""}" data-id="${esc(report.id)}">
        <div class="date">${esc(formatReportTime(report.created_at || report.report_date))}</div>
        <h3>${esc(report.stock_name)}（${esc(report.stock_code)}）</h3>
        <div class="meta"><span>${esc(report.research_mode || "旧版个股")}</span>${report.model_name ? `<span>${esc(report.model_name)}</span>` : ""}${reportChars ? `<span>${reportChars}字</span>` : ""}${warning}</div>
      </div>`;
  }).join("") || '<div class="empty-state"><span>还没有匹配的个股报告</span></div>';
  $$("#stock-report-list .report-item").forEach((item) => {
    item.onclick = () => openStockReport(item.dataset.id);
  });
}

async function openStockReport(id) {
  try {
    const report = await api(`/api/stocks/reports/${id}`);
    state.activeStockReport = id;
    state.activeStockMarkdown = report.report_markdown || "";
    renderStockReports();
    const researchMode = report.report_json?.research_mode || "旧版个股";
    $("#stock-meta-info").innerHTML = `<b>${esc(report.stock_name)}（${esc(report.stock_code)}）</b><span>${esc(formatReportTime(report.created_at))}</span><span>${esc(researchMode)}</span>${report.model_name ? `<span>${esc(report.model_name)}</span>` : ""}`;
    $("#copy-stock-report").hidden = false;
    $("#stock-markdown").innerHTML = markdown(report.report_markdown);
  } catch (error) {
    toast(error.message, true);
  }
}

async function generateStockReport() {
  const stockCode = $("#stock-code").value.trim();
  const profile = $("#stock-profile").value;
  const readerProfile = $("#stock-reader-profile").value;
  const documentMode = $("#stock-document-mode").value;
  const researchMode = $("#stock-research-mode").value;
  const refreshMode = $("#stock-refresh-mode")?.value || "smart";
  const focus = $("#stock-focus").value.trim();
  const button = $("#generate-stock-report");
  const statusEl = $("#stock-run-status");
  if (!stockCode) return toast("请输入股票代码（支持 6 位 A股或港股如 02509.HK）", true);
  if (!profile) return toast("请选择个股分析模型", true);
  button.disabled = true;
  button.textContent = "生成中…";
  if (statusEl) {
    statusEl.hidden = false;
    statusEl.style.color = "";
    statusEl.textContent = `正在为「${stockCode}」按分层策略采集数据与公告并调用模型分析…`;
  }
  try {
    const run = await startFreshResearch("stock", {
      stock_code: stockCode,
      profile_id: profile,
      reader_profile_id: readerProfile,
      document_mode: documentMode,
      research_mode: researchMode,
      refresh_mode: refreshMode,
      focus,
    }, button);
    state.stock_reports = await api("/api/stocks/reports");
    renderStockReports();
    await openStockReport(run.report_id);
    const doneMsg = run.status === "completed_with_gaps" ? "个股研究已生成，数据缺口已明确标注" : "个股基本面研究已生成并保存";
    if (statusEl) statusEl.textContent = doneMsg;
    toast(doneMsg);
  } catch (error) {
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.style.color = "#b91c1c";
      statusEl.textContent = `生成失败：${error.message}`;
    }
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "采集并生成个股研究";
  }
}

function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  let binary = "";
  for (let index = 0; index < bytes.length; index += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunkSize));
  }
  return btoa(binary);
}

async function uploadStockDocument() {
  const stockCode = $("#stock-code").value.trim();
  const files = Array.from($("#stock-document-file").files || []);
  const button = $("#upload-stock-document");
  if (!stockCode) return toast("请先填写股票代码", true);
  if (!files.length) return toast("请选择要上传的年报/季报/公告文件", true);
  button.disabled = true;
  button.textContent = "上传中…";
  $("#stock-upload-status").textContent = "正在写入本地一级来源缓存…";
  try {
    const warnings = [];
    let totalChars = 0;
    let cacheCount = 0;
    for (const file of files) {
      $("#stock-upload-status").textContent = `正在上传 ${file.name}（${files.indexOf(file) + 1}/${files.length}）…`;
      const contentBase64 = arrayBufferToBase64(await file.arrayBuffer());
      const result = await api("/api/stocks/documents/upload", {
        method: "POST",
        body: JSON.stringify({
          stock_code: stockCode,
          filename: file.name,
          title: file.name,
          content_base64: contentBase64,
        }),
      });
      totalChars += result.extracted_chars || 0;
      cacheCount = result.cache?.text_file_count || cacheCount;
      if (result.warnings?.length) warnings.push(`${file.name}: ${result.warnings.join("；")}`);
    }
    const warning = warnings.length ? `；提示：${warnings.join("；")}` : "";
    $("#stock-upload-status").textContent = `已上传 ${files.length} 个文件，当前本地文本材料 ${cacheCount} 份，本次合计提取 ${totalChars} 字${warning}`;
    toast(`已上传 ${files.length} 个一级来源文件，后续个股分析会自动读取`);
  } catch (error) {
    $("#stock-upload-status").textContent = error.message;
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "上传到本地一级来源缓存";
  }
}

function mdCell(value = "") {
  return String(value ?? "").replace(/\r?\n/g, " ").replace(/\|/g, "｜").trim();
}

function renderIndustryReports() {
  const q = ($("#industry-search")?.value || "").trim().toLowerCase();
  const list = (state.industry_reports || []).filter((report) => {
    if (!q) return true;
    return `${report.report_title || ""} ${report.chain_name || ""} ${report.model_name || ""}`.toLowerCase().includes(q);
  });
  $("#industry-report-count").textContent = list.length;
  $("#industry-report-list").innerHTML = list.map((report) => `
    <div class="report-item ${state.activeIndustryReport === report.id ? "active" : ""}" data-id="${esc(report.id)}">
      <div class="date">${esc(formatReportTime(report.created_at || report.report_date))}</div>
      <h3>${esc(report.report_title || report.chain_name)}</h3>
      <div class="meta"><span>${esc(report.chain_name || "")}</span>${report.model_name ? `<span>${esc(report.model_name)}</span>` : ""}${report.prompt_version ? `<span>${esc(report.prompt_version)}</span>` : ""}</div>
    </div>`).join("") || '<div class="empty-state"><span>还没有匹配的产业链报告</span></div>';
  $$("#industry-report-list .report-item").forEach((item) => {
    item.onclick = () => openIndustryReport(item.dataset.id);
  });
}

function industryNodesMarkdown(nodes = []) {
  if (!nodes.length) return "";
  const rows = nodes.map((node) => `| ${mdCell(node.node_type)} | ${mdCell(node.node_name)} | ${mdCell(node.description)} | ${mdCell(node.confidence)} |`).join("\n");
  return `\n\n## 产业链节点\n\n| 类型 | 节点 | 说明 | 置信度 |\n| --- | --- | --- | --- |\n${rows}`;
}

async function openIndustryReport(id) {
  try {
    const report = await api(`/api/industry/reports/${id}`);
    state.activeIndustryReport = id;
    const fullMarkdown = `${report.report_markdown || ""}${industryNodesMarkdown(report.nodes || [])}`;
    state.activeIndustryMarkdown = fullMarkdown;
    renderIndustryReports();
    $("#industry-meta-info").innerHTML = `<b>${esc(report.chain_name)}</b><span>${esc(formatReportTime(report.created_at))}</span>${report.model_name ? `<span>${esc(report.model_name)}</span>` : ""}`;
    $("#copy-industry-report").hidden = false;
    $("#industry-markdown").innerHTML = markdown(fullMarkdown);
  } catch (error) {
    toast(error.message, true);
  }
}

async function generateIndustryReport() {
  const chainName = $("#chain-name").value.trim();
  const depth = $("#chain-depth").value;
  const profile = $("#industry-profile").value;
  const refreshMode = $("#industry-refresh-mode")?.value || "smart";
  const focus = $("#chain-focus").value.trim();
  const button = $("#generate-industry-report");
  const statusEl = $("#industry-run-status");
  if (!chainName) return toast("请输入产业链名称", true);
  if (!profile) return toast("请选择产业链研究模型", true);
  button.disabled = true;
  button.textContent = "生成中…";
  if (statusEl) {
    statusEl.hidden = false;
    statusEl.style.color = "";
    statusEl.textContent = `正在为「${chainName}」按分层策略采集行业/新闻数据并调用模型推演…`;
  }
  try {
    const run = await startFreshResearch("industry", { chain_name: chainName, depth, profile_id: profile, refresh_mode: refreshMode, focus }, button);
    state.industry_reports = await api("/api/industry/reports");
    renderIndustryReports();
    await openIndustryReport(run.report_id);
    const doneMsg = run.status === "completed_with_gaps" ? "产业链研究已生成（存在部分数据缺口，已在报告前提标注）" : "产业链研究已生成并保存";
    if (statusEl) statusEl.textContent = doneMsg;
    toast(doneMsg);
  } catch (error) {
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.style.color = "#b91c1c";
      statusEl.textContent = `生成失败：${error.message}`;
    }
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "采集并生成产业链研究";
  }
}

function actionName(action = "") {
  return ({ buy: "买入", sell: "卖出", add: "加仓", reduce: "减仓" }[action] || action || "交易");
}

function ratioText(value) {
  if (value === null || value === undefined || value === "") return "未填";
  const number = Number(value);
  if (!Number.isFinite(number)) return String(value);
  return `${(number * 100).toFixed(2)}%`;
}

function syncAttributionForTrade(tradeId) {
  if (!tradeId) return;
  const latest = (state.attributions || []).find((review) => review.trade_record_id === tradeId);
  if (latest) {
    openAttribution(latest.id);
  } else {
    state.activeAttribution = null;
    $("#attribution-markdown").innerHTML = '<div class="empty-state"><b>该笔交易尚未生成归因复盘</b><span>填写上方当前价格与基准/行业收益后点击“生成归因复盘”。</span></div>';
  }
}

function renderAttributionView() {
  const trades = state.trades || [];
  const attributions = state.attributions || [];
  const prevSelected = $("#attribution-trade").value;
  $("#attribution-count").textContent = attributions.length;
  $("#attribution-trade").innerHTML = trades.map((trade) => `
    <option value="${esc(trade.id)}">${esc(trade.trade_date)} · ${esc(trade.stock_name)}（${esc(trade.stock_code)}）· ${esc(actionName(trade.action))}</option>
  `).join("") || '<option value="">暂无交易记录</option>';
  if (prevSelected && trades.some((trade) => trade.id === prevSelected)) {
    $("#attribution-trade").value = prevSelected;
  }
  $("#trade-list").innerHTML = trades.map((trade) => {
    const related = attributions.filter((item) => item.trade_record_id === trade.id);
    const latest = related[0];
    return `
      <article class="idea-card" data-trade-id="${esc(trade.id)}">
        <div class="idea-top"><h3>${esc(trade.stock_name)}（${esc(trade.stock_code)}）</h3><span class="tag">${esc(actionName(trade.action))}</span></div>
        <p>${esc(trade.trade_date)}｜${Number(trade.price || 0).toFixed(2)} × ${Number(trade.quantity || 0).toFixed(0)}｜成本 ${Number(trade.amount || 0).toFixed(2)}</p>
        <p>${esc(trade.trade_reason || trade.thesis || "未填写交易理由")}</p>
        <div class="idea-foot">${related.length ? `已复盘 ${related.length} 次｜最近收益 ${ratioText(latest.pnl_pct)}` : "尚未生成归因复盘"}</div>
      </article>`;
  }).join("") || '<div class="empty-state"><b>还没有交易记录</b><span>先在左侧保存一笔交易，再做归因。</span></div>';
  $$("#trade-list .idea-card").forEach((item) => {
    item.onclick = () => {
      $("#attribution-trade").value = item.dataset.tradeId;
      syncAttributionForTrade(item.dataset.tradeId);
    };
  });
}

function openAttribution(id) {
  const review = (state.attributions || []).find((item) => item.id === id);
  if (!review) return;
  state.activeAttribution = id;
  const header = [
    `# ${review.stock_name || ""}（${review.stock_code || ""}）归因复盘`,
    "",
    "| 指标 | 数值 |",
    "| --- | --- |",
    `| 当前价格 | ${review.current_price ?? "未填"} |`,
    `| 浮动盈亏 | ${Number(review.unrealized_pnl || 0).toFixed(2)} |`,
    `| 持仓收益率 | ${ratioText(review.pnl_pct)} |`,
    `| 相对基准超额 | ${ratioText(review.excess_return_vs_benchmark)} |`,
    `| 相对行业超额 | ${ratioText(review.excess_return_vs_industry)} |`,
    "",
  ].join("\n");
  $("#attribution-markdown").innerHTML = markdown(`${header}${review.review_conclusion || ""}`);
}

async function saveTrade() {
  const body = {
    trade_date: $("#trade-date").value || todayShanghaiDate(),
    action: $("#trade-action").value,
    stock_code: $("#trade-code").value.trim(),
    stock_name: $("#trade-name").value.trim(),
    price: Number($("#trade-price").value || 0),
    quantity: Number($("#trade-quantity").value || 0),
    fee: Number($("#trade-fee").value || 0),
    trade_reason: $("#trade-reason").value.trim(),
    thesis: $("#trade-thesis").value.trim(),
  };
  if (!body.stock_code) return toast("请输入股票代码", true);
  if (!body.price || !body.quantity) return toast("请填写成交价格和数量", true);
  const button = $("#save-trade");
  button.disabled = true;
  button.textContent = "保存中…";
  try {
    const result = await api("/api/attribution/trades", { method: "POST", body: JSON.stringify(body) });
    state.trades = result.trades || [];
    renderAttributionView();
    $("#attribution-trade").value = result.trade.id;
    syncAttributionForTrade(result.trade.id);
    toast("交易已保存");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "保存交易";
  }
}

async function generateAttribution() {
  const tradeId = $("#attribution-trade").value;
  const profile = $("#attribution-profile").value;
  const body = {
    trade_id: tradeId,
    profile_id: profile,
    current_price: Number($("#attribution-current-price").value || 0),
    benchmark_return: $("#attribution-benchmark").value,
    industry_return: $("#attribution-industry-return").value,
    plan_followed: $("#attribution-plan-followed").value === "true",
  };
  if (!tradeId) return toast("请选择交易记录", true);
  if (!profile) return toast("请选择归因模型", true);
  if (!body.current_price) return toast("请填写当前价格", true);
  const button = $("#generate-attribution");
  button.disabled = true;
  button.textContent = "生成中…";
  try {
    const result = await api("/api/attribution/reviews/generate", { method: "POST", body: JSON.stringify(body) });
    state.attributions = result.attributions || [];
    renderAttributionView();
    $("#attribution-trade").value = tradeId;
    openAttribution(result.review.id);
    toast("归因复盘已生成并保存");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "生成归因复盘";
  }
}

function updateProfileEngine() {
  const style = $("#profile-style").value;
  const isLocalCli = style === "codex_cli" || style === "agy_cli";
  const current = state.profiles.find((item) => item.id === $("#profile-id").value);
  const hasSavedKey = !!(current && current.key_present);
  $("#profile-base").required = !isLocalCli;
  $("#profile-model").required = !isLocalCli;
  $("#profile-key").disabled = isLocalCli;
  if (style === "agy_cli") {
    $("#profile-provider").value = "agy_cli";
    $("#profile-model").placeholder = "例如 gemini-4-neon-high（留空用默认）";
    $("#key-status").textContent = "使用本机 Antigravity 登录账户；不需要 API Key";
    $("#delete-key").style.visibility = "hidden";
  } else if (style === "codex_cli") {
    $("#profile-provider").value = "codex_cli";
    $("#profile-model").placeholder = "留空使用 Codex 默认模型";
    $("#key-status").textContent = "使用本机 Codex 登录账户；不需要 API Key";
    $("#delete-key").style.visibility = "hidden";
  } else {
    if (["codex_cli", "agy_cli"].includes($("#profile-provider").value)) $("#profile-provider").value = "openai";
    $("#profile-model").placeholder = "gpt-5.5 / gemini-2.5-pro 或其他模型";
    $("#key-status").textContent = hasSavedKey ? "已保存在 Keychain" : "尚未保存";
    $("#delete-key").style.visibility = hasSavedKey ? "visible" : "hidden";
  }
}

function renderProfiles() {
  const enabled = state.profiles.filter((profile) => profile.enabled);
  const options = enabled.map((profile) => `<option value="${esc(profile.id)}">${esc(profile.name)}${profile.model ? ` · ${esc(profile.model)}` : ""}</option>`).join("");
  const chatSelected = $("#chat-profile")?.value;
  const reportSelected = $("#report-profile")?.value || state.settings.report_profile_id || "agy-local";
  const ovSelected = $("#ov-profile")?.value || "agy-local";
  const stockSelected = $("#stock-profile")?.value || reportSelected;
  const stockReaderSelected = $("#stock-reader-profile")?.value || stockSelected || reportSelected;
  const industrySelected = $("#industry-profile")?.value || reportSelected;
  const attributionSelected = $("#attribution-profile")?.value || reportSelected;
  const sessionProfile = $("#research-session-profile")?.value || "agy-local";
  if ($("#research-session-profile")) {
    $("#research-session-profile").innerHTML = options;
    if (enabled.some((p) => p.id === sessionProfile)) $("#research-session-profile").value = sessionProfile;
  }
  if ($("#ov-profile")) {
    $("#ov-profile").innerHTML = options;
    if (enabled.some((p) => p.id === ovSelected)) $("#ov-profile").value = ovSelected;
  }
  if ($("#chat-profile")) {
    $("#chat-profile").innerHTML = options;
    if (enabled.some((profile) => profile.id === chatSelected)) $("#chat-profile").value = chatSelected;
  }
  if ($("#report-profile")) {
    $("#report-profile").innerHTML = options;
    if (enabled.some((profile) => profile.id === reportSelected)) $("#report-profile").value = reportSelected;
  }
  if ($("#stock-reader-profile")) {
    $("#stock-reader-profile").innerHTML = options;
    if (enabled.some((profile) => profile.id === stockReaderSelected)) $("#stock-reader-profile").value = stockReaderSelected;
  }
  if ($("#stock-profile")) {
    $("#stock-profile").innerHTML = options;
    if (enabled.some((profile) => profile.id === stockSelected)) $("#stock-profile").value = stockSelected;
  }
  if ($("#industry-profile")) {
    $("#industry-profile").innerHTML = options;
    if (enabled.some((profile) => profile.id === industrySelected)) $("#industry-profile").value = industrySelected;
  }
  if ($("#attribution-profile")) {
    $("#attribution-profile").innerHTML = options;
    if (enabled.some((profile) => profile.id === attributionSelected)) $("#attribution-profile").value = attributionSelected;
  }
  $("#profile-list").innerHTML = state.profiles.map((profile) => {
    const isLocal = profile.api_style === "codex_cli" || profile.api_style === "agy_cli";
    const statusText = isLocal ? "● 本机账户" : profile.key_present ? "● 已配置" : "○ 无密钥";
    return `
      <div class="profile-card ${state.activeProfile === profile.id ? "active" : ""}" data-id="${esc(profile.id)}">
        <div><b>${esc(profile.name)}</b><small>${esc(profile.model || "默认模型")} · ${esc(profile.api_style)}</small></div>
        <span class="key-indicator ${profile.key_present || isLocal ? "ready" : ""}">${statusText}</span>
      </div>`;
  }).join("");
  $$(".profile-card").forEach((item) => { item.onclick = () => selectProfile(item.dataset.id); });
  if (!state.activeProfile && state.profiles.length) selectProfile(state.profiles[0].id);
}

function selectProfile(id) {
  state.activeProfile = id;
  const profile = state.profiles.find((item) => item.id === id);
  if (!profile) return;
  $("#profile-form-title").textContent = `编辑模型 · ${profile.name}`;
  $("#profile-id").value = profile.id;
  $("#profile-name").value = profile.name;
  $("#profile-provider").value = profile.provider_type;
  $("#profile-base").value = profile.base_url;
  $("#profile-model").value = profile.model;
  $("#profile-style").value = profile.api_style;
  $("#profile-temperature").value = profile.temperature;
  $("#profile-context-tokens").value = profile.context_tokens || 64000;
  $("#profile-output-chars").value = profile.output_char_budget ?? 50000;
  $("#profile-tokens").value = profile.max_tokens;
  $("#profile-timeout").value = profile.timeout || 120;
  $("#profile-enabled").checked = !!profile.enabled;
  $("#profile-key").value = "";
  updateProfileEngine();
  renderProfilesActive();
}

function renderProfilesActive() {
  $$(".profile-card").forEach((item) => item.classList.toggle("active", item.dataset.id === state.activeProfile));
}

function renderConversations() {
  $("#conversation-list").innerHTML = state.conversations.map((conversation) => `
    <div class="conversation-item ${state.activeConversation === conversation.id ? "active" : ""}" data-id="${conversation.id}">
      ${esc(conversation.title)}<small>${conversation.message_count || 0} 条消息 · ${esc((conversation.updated_at || "").slice(0, 10))}</small>
    </div>`).join("") || '<div class="empty-state"><span>还没有对话</span></div>';
  $$(".conversation-item").forEach((item) => { item.onclick = () => openConversation(item.dataset.id); });
}

async function openConversation(id) {
  state.activeConversation = id;
  const conversation = state.conversations.find((item) => item.id === id);
  $("#chat-title").textContent = conversation?.title || "临时对话";
  renderConversations();
  try {
    const messages = await api(`/api/conversations/${id}/messages`);
    renderMessages(messages);
  } catch (error) {
    toast(error.message, true);
  }
}

function renderMessages(messages) {
  $("#messages").innerHTML = messages.length
    ? messages.map((message) => `<div class="message ${message.role}"><div class="bubble markdown">${markdown(message.content)}</div></div>`).join("")
    : '<div class="empty-state"><b>开始一段临时研究对话</b><span>系统会自动带入最近报告与有效观点，并要求给出可证伪条件。</span></div>';
  $("#messages").scrollTop = $("#messages").scrollHeight;
}

async function sendChat() {
  const content = $("#chat-input").value.trim();
  const profile = $("#chat-profile").value;
  if (!content) return;
  if (!profile) return toast("请选择对话模型", true);
  const button = $("#send-chat");
  button.disabled = true;
  button.textContent = "思考中…";
  try {
    const result = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({ content, profile_id: profile, conversation_id: state.activeConversation, save_as_idea: $("#save-as-idea").checked }),
    });
    state.activeConversation = result.conversation_id;
    $("#chat-input").value = "";
    $("#save-as-idea").checked = false;
    state.conversations = await api("/api/conversations");
    renderConversations();
    await openConversation(result.conversation_id);
    if (result.idea) {
      state.ideas = await api("/api/ideas");
      renderIdeas();
      toast("回答完成，观点已沉淀");
    } else {
      toast("回答完成");
    }
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.innerHTML = "发送 <span>↗</span>";
  }
}

function renderIdeas() {
  $("#idea-count").textContent = state.ideas.length;
  $("#idea-list").innerHTML = state.ideas.map((idea) => `
    <article class="idea-card">
      <div class="idea-top"><h3>${esc(idea.title)}</h3><span class="tag">${esc(idea.status)}</span></div>
      <p>${esc(idea.content)}</p>
      <div>${(idea.tags || []).map((tag) => `<span class="tag">${esc(tag)}</span>`).join("")}</div>
      <div class="idea-foot">确信度 ${idea.conviction}/5 · ${esc(idea.time_horizon)} · ${esc((idea.updated_at || "").slice(0, 10))}</div>
    </article>`).join("") || '<div class="empty-state"><b>观点会在这里积累</b><span>它们会进入后续模型对话，但始终被视为等待验证的假设。</span></div>';
}

async function saveIdea() {
  const body = {
    title: $("#idea-title").value.trim(),
    content: $("#idea-content").value.trim(),
    tags: $("#idea-tags").value,
    conviction: Number($("#idea-conviction").value),
    time_horizon: $("#idea-horizon").value,
  };
  if (!body.title || !body.content) return toast("请填写标题和内容", true);
  try {
    await api("/api/ideas", { method: "POST", body: JSON.stringify(body) });
    state.ideas = await api("/api/ideas");
    renderIdeas();
    $("#idea-title").value = "";
    $("#idea-content").value = "";
    $("#idea-tags").value = "";
    toast("观点已进入研究记忆");
  } catch (error) {
    toast(error.message, true);
  }
}

async function saveProfile(event) {
  event.preventDefault();
  const id = $("#profile-id").value;
  const body = {
    id,
    name: $("#profile-name").value,
    provider_type: $("#profile-provider").value,
    base_url: $("#profile-base").value,
    model: $("#profile-model").value,
    api_style: $("#profile-style").value,
    temperature: Number($("#profile-temperature").value),
    context_tokens: Number($("#profile-context-tokens").value),
    output_char_budget: Number($("#profile-output-chars").value),
    max_tokens: Number($("#profile-tokens").value),
    timeout: Number($("#profile-timeout").value),
    enabled: $("#profile-enabled").checked,
  };
  try {
    const profile = await api(id ? `/api/profiles/${id}` : "/api/profiles", { method: id ? "PUT" : "POST", body: JSON.stringify(body) });
    const key = ["codex_cli", "agy_cli"].includes(body.api_style) ? "" : $("#profile-key").value.trim();
    if (key) await api(`/api/profiles/${profile.id}/key`, { method: "POST", body: JSON.stringify({ api_key: key }) });
    state.profiles = await api("/api/profiles");
    state.activeProfile = profile.id;
    renderProfiles();
    selectProfile(profile.id);
    toast(key ? "模型配置和密钥已保存" : "模型配置已保存");
  } catch (error) {
    toast(error.message, true);
  }
}

async function deleteKey() {
  const id = $("#profile-id").value;
  if (!id) return;
  try {
    await api(`/api/profiles/${id}/key`, { method:'DELETE' });
    state.profiles = await api("/api/profiles");
    renderProfiles();
    selectProfile(id);
    toast("密钥已从 Keychain 删除");
  } catch (error) {
    toast(error.message, true);
  }
}

function newProfile() {
  state.activeProfile = null;
  $("#profile-form-title").textContent = "新增模型";
  $("#profile-form").reset();
  $("#profile-id").value = "";
  $("#profile-style").value = "openai_chat";
  $("#profile-provider").value = "openai";
  $("#profile-temperature").value = 0.3;
  $("#profile-context-tokens").value = 64000;
  $("#profile-output-chars").value = 50000;
  $("#profile-tokens").value = 6000;
  $("#profile-timeout").value = 120;
  $("#profile-enabled").checked = true;
  $("#profile-key").value = "";
  updateProfileEngine();
  renderProfilesActive();
}

function renderResearchSessions() {
  $("#research-session-select").innerHTML = '<option value="">选择会话</option>' +
    state.research_sessions.map((s) => `<option value="${esc(s.id)}">${esc(s.title)} · ${esc(s.subject)}</option>`).join("");
  $("#research-session-select").value = state.activeResearchSession?.id || "";
}

async function openResearchSession(id) {
  if (!id) return;
  const session = await api(`/api/research-sessions/${id}`);
  state.activeResearchSession = session;
  $("#research-session-heading").textContent = `${session.title} · ${session.subject}`;
  $("#research-session-module").value = session.module;
  $("#research-session-subject").value = session.subject;
  $("#research-session-title").value = session.title;
  $("#research-session-questions").value = (session.questions || []).map((q) => q.text).join("\n");
  $("#research-session-messages").innerHTML = (session.messages || []).map((m) =>
    `<div class="session-message ${m.role === "user" ? "user" : "assistant"}"><b>${m.role === "user" ? "你的问题与补充" : "研究回复"}</b>${markdown(m.content)}</div>`).join("") || '<div class="empty-state"><b>会话已就绪</b><span>现在可以提出问题并逐轮完善研究。</span></div>';
  const memory = session.memory || {};
  $("#research-memory-status").textContent = memory.revision
    ? `记忆版本 ${memory.revision} · ${memory.updated_at} · ${memory.kind === "summary" ? "已整理并保存" : "讨论已备份，记忆整理未完成"}`
    : "首次研究；每轮回复完成后自动整理并保存";
  const labels = { focus: "长期关注", hypotheses: "待验证假设", assessments: "历史分析判断", evidence: "引用证据（仍需核验）", unresolved: "未解决问题", next_steps: "下一步" };
  const summaryObj = (memory.summary && typeof memory.summary === "object") ? memory.summary : {};
  const summaryText = Object.entries(summaryObj).map(([k, v]) => {
    const items = Array.isArray(v) ? v : (v ? [String(v)] : []);
    return `${labels[k] || k}：\n${items.map((x) => `• ${x}`).join("\n")}`;
  }).join("\n\n");
  $("#research-memory-content").textContent = summaryText + (memory.pending_turns?.length ? `\n\n另有 ${memory.pending_turns.length} 轮原始讨论待整理，下次对话会读取。` : "");
  renderResearchSessions();
}

async function saveResearchQuestions() {
  const s = state.activeResearchSession;
  if (!s) throw new Error("请先建立或选择研究会话");
  const questions = $("#research-session-questions").value.split("\n").map((q) => q.trim()).filter(Boolean);
  await api(`/api/research-sessions/${s.id}`, { method: "PUT", body: JSON.stringify({ questions }) });
}

async function sessionAction(button, action) {
  if (button.disabled) return;
  const originalText = button.textContent;
  button.disabled = true;
  try {
    await action();
  } catch (e) {
    toast(e.message, true);
  } finally {
    button.disabled = false;
    button.textContent = originalText;
  }
}

async function sendResearchSessionMessage() {
  await sessionAction($("#research-session-send"), async () => {
    await saveResearchQuestions();
    const s = state.activeResearchSession;
    const content = $("#research-session-input").value.trim();
    if (!content) throw new Error("请输入研究问题");
    await api(`/api/research-sessions/${s.id}/chat`, {
      method: "POST",
      body: JSON.stringify({
        content,
        profile_id: $("#research-session-profile").value,
        include_as_question: $("#research-session-include").checked,
      }),
    });
    $("#research-session-input").value = "";
    await openResearchSession(s.id);
  });
}

function bindEvents() {
  $$(".nav-item").forEach((item) => { item.onclick = () => switchView(item.dataset.view); });
  window.addEventListener("hashchange", () => {
    const hash = window.location.hash.replace(/^#/, "");
    if (viewMeta[hash]) switchView(hash, false);
  });

  if ($("#report-search")) $("#report-search").oninput = renderReports;
  if ($("#report-frequency")) $("#report-frequency").onchange = renderReports;
  $("#stock-search").oninput = renderStockReports;
  $("#industry-search").oninput = renderIndustryReports;

  if ($("#sync-reports")) {
    $("#sync-reports").onclick = async () => {
      try {
        const result = await api("/api/reports/sync", { method: "POST", body: "{}" });
        state.reports = result.reports;
        renderReports();
        toast(`已同步：新增 ${result.result.imported}，更新 ${result.result.updated}`);
      } catch (error) {
        toast(error.message, true);
      }
    };
  }

  if ($("#generate-report")) $("#generate-report").onclick = generateReport;
  $("#open-etf-window").onclick = () => window.open(state.etfUrl, "_blank", "noopener,noreferrer");
  $("#retry-etf-panel").onclick = () => ensureEtfPanel(true);
  $("#ov-refresh").onclick = () => loadOverview(true);
  $("#ov-synthesize").onclick = synthesizeOverview;
  $("#ov-copy-synth").onclick = () => copyMarkdown(state.activeSynthMarkdown, "综合研判");
  if ($("#ov-legacy-report-history")) {
    $("#ov-legacy-report-history").onchange = (event) => {
      if (event.target.value) openLegacyReportInOverview(event.target.value);
    };
  }
  $("#ov-jump-etf").onclick = () => switchView("etf");
  $$("#ov-trend-days .ov-seg-btn").forEach((btn) => {
    btn.onclick = () => {
      $$("#ov-trend-days .ov-seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.thermoDays = Number(btn.dataset.days || 60);
      loadThermometerHistory(false);
    };
  });
  if ($("#ov-trend-benchmark")) {
    $("#ov-trend-benchmark").onchange = () => {
      state.thermoBenchmark = $("#ov-trend-benchmark").value || "sh000300";
      loadThermometerHistory(false);
    };
  }
  if ($("#ov-trend-show-macro")) {
    $("#ov-trend-show-macro").onchange = () => {
      if (state.thermoHistory) renderThermometerTrend(state.thermoHistory);
    };
  }
  if ($("#ov-trend-show-sent")) {
    $("#ov-trend-show-sent").onchange = () => {
      if (state.thermoHistory) renderThermometerTrend(state.thermoHistory);
    };
  }
  $("#ov-toggle-omo-form").onclick = () => {
    const f = $("#ov-omo-form");
    f.hidden = !f.hidden;
    if (!f.hidden && !$("#omo-date").value) $("#omo-date").value = todayShanghaiDate();
  };
  $("#ov-omo-form").onsubmit = async (event) => {
    event.preventDefault();
    try {
      await api("/api/overview/omo", {
        method: "POST",
        body: JSON.stringify({
          date: $("#omo-date").value || todayShanghaiDate(),
          injection_yi: Number($("#omo-inj").value),
          maturity_yi: Number($("#omo-mat").value),
          rate_pct: $("#omo-rate").value ? Number($("#omo-rate").value) : null,
        }),
      });
      $("#ov-omo-form").hidden = true;
      await loadOverview(false);
      toast("央行逆回购净投放已更新并重算宏观温度");
    } catch (err) {
      toast(err.message, true);
    }
  };
  $("#ov-toggle-brief-form").onclick = () => {
    const f = $("#ov-brief-form");
    f.hidden = !f.hidden;
    if (!f.hidden && !$("#brief-date").value) $("#brief-date").value = todayShanghaiDate();
  };
  $("#ov-brief-form").onsubmit = async (event) => {
    event.preventDefault();
    const btn = $("#brief-submit");
    const file = ($("#brief-file").files || [])[0];
    const title = $("#brief-title").value.trim();
    const contentText = $("#brief-content").value.trim();
    if (!file && !contentText) return toast("请上传研报文件或粘贴正文内容", true);
    btn.disabled = true;
    btn.textContent = "保存中…";
    try {
      const payload = {
        title: title || (file ? file.name : "未命名研报资料"),
        category: $("#brief-category").value,
        source: $("#brief-source").value.trim() || "手动投喂",
        source_date: $("#brief-date").value || todayShanghaiDate(),
        content_text: contentText,
      };
      if (file) {
        payload.filename = file.name;
        payload.content_base64 = arrayBufferToBase64(await file.arrayBuffer());
      }
      const res = await api("/api/briefings", { method: "POST", body: JSON.stringify(payload) });
      if (state.overview) state.overview.briefings = res.briefings;
      renderOverviewBriefings(res.briefings);
      $("#ov-brief-form").reset();
      $("#ov-brief-form").hidden = true;
      toast("研报资料已入库并纳入推演上下文");
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "保存并纳入推演";
    }
  };
  $("#ov-synth-history").onchange = (event) => {
    const found = (state.overview?.syntheses || []).find((s) => s.id === event.target.value);
    if (found) renderOverviewSynthesis(found);
  };
  if ($("#ov-open-synth-page")) $("#ov-open-synth-page").onclick = openOverviewDocInNewTab;
  if ($("#ov-open-synth-modal")) $("#ov-open-synth-modal").onclick = openOverviewDocModal;
  if ($("#ov-synth-preview-wrap")) {
    $("#ov-synth-preview-wrap").onclick = () => {
      if (state.activeOverviewDoc?.markdown) openOverviewDocInNewTab();
    };
  }
  if ($("#ov-modal-open-tab")) $("#ov-modal-open-tab").onclick = openOverviewDocInNewTab;
  if ($("#ov-modal-copy")) {
    $("#ov-modal-copy").onclick = async () => {
      if (!state.activeOverviewDoc?.markdown) return;
      await navigator.clipboard.writeText(state.activeOverviewDoc.markdown);
      toast("已复制完整研判 Markdown");
    };
  }
  if ($("#ov-modal-close")) $("#ov-modal-close").onclick = closeOverviewDocModal;
  if ($("#ov-synth-modal-backdrop")) $("#ov-synth-modal-backdrop").onclick = closeOverviewDocModal;
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $("#ov-synth-modal") && !$("#ov-synth-modal").hidden) {
      closeOverviewDocModal();
    }
  });
  $("#ov-toggle-cat-form").onclick = () => {
    const f = $("#ov-cat-form");
    f.hidden = !f.hidden;
    if (!f.hidden && !$("#cat-date").value) $("#cat-date").value = todayShanghaiDate();
  };
  $("#ov-cat-form").onsubmit = async (event) => {
    event.preventDefault();
    try {
      const res = await api("/api/catalysts", {
        method: "POST",
        body: JSON.stringify({
          event_date: $("#cat-date").value,
          category: $("#cat-category").value,
          stock_code: $("#cat-code").value.trim(),
          stock_name: $("#cat-name").value.trim(),
          title: $("#cat-title").value.trim(),
          impact: $("#cat-impact").value,
          verification_note: $("#cat-note").value.trim(),
        }),
      });
      if (state.overview) state.overview.catalysts = res.catalysts;
      renderOverviewCatalysts(res.catalysts);
      $("#ov-cat-form").reset();
      $("#ov-cat-form").hidden = true;
      toast("催化剂节点已保存");
    } catch (err) {
      toast(err.message, true);
    }
  };
  $("#ov-toggle-wl-form").onclick = () => { $("#ov-wl-form").hidden = !$("#ov-wl-form").hidden; };
  if ($("#ov-wl-quant-check")) $("#ov-wl-quant-check").onclick = runWatchlistQuantCheck;
  if ($("#stock-quick-check")) $("#stock-quick-check").onclick = runStockQuickQuantCheck;
  if ($("#stock-tracking-refresh")) $("#stock-tracking-refresh").onclick = refreshStockReportTracking;
  const openGuide = () => {
    if ($("#usage-guide-modal")) {
      $("#usage-guide-modal").hidden = false;
      document.body.style.overflow = "hidden";
    }
  };
  const closeGuide = () => {
    if ($("#usage-guide-modal")) {
      $("#usage-guide-modal").hidden = true;
      document.body.style.overflow = "";
    }
  };
  if ($("#open-usage-guide")) $("#open-usage-guide").onclick = openGuide;
  if ($("#usage-guide-close")) $("#usage-guide-close").onclick = closeGuide;
  if ($("#usage-guide-backdrop")) $("#usage-guide-backdrop").onclick = closeGuide;
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $("#usage-guide-modal") && !$("#usage-guide-modal").hidden) closeGuide();
  });
  $("#ov-wl-form").onsubmit = async (event) => {
    event.preventDefault();
    try {
      await api("/api/watchlist", {
        method: "POST",
        body: JSON.stringify({
          stock_code: $("#wl-code").value.trim(),
          stock_name: $("#wl-name").value.trim(),
          portfolio_role: $("#wl-role").value,
          target_weight_pct: Number($("#wl-weight").value || 0),
          factor_tag: $("#wl-factor").value.trim(),
          valuation_zone: $("#wl-val").value.trim(),
          core_thesis: $("#wl-thesis").value.trim(),
          invalidation_line: $("#wl-invalid").value.trim(),
        }),
      });
      $("#ov-wl-form").reset();
      $("#ov-wl-form").hidden = true;
      await loadOverview(false);
      toast("观察池标的已保存并重新体检");
    } catch (err) {
      toast(err.message, true);
    }
  };
  if ($("#copy-report")) $("#copy-report").onclick = () => copyMarkdown(state.activeReportMarkdown, "历史归档报告");
  if ($("#delete-report")) $("#delete-report").onclick = deleteReport;
  $("#generate-stock-report").onclick = generateStockReport;
  $("#copy-stock-report").onclick = () => copyMarkdown(state.activeStockMarkdown, "个股报告");
  $("#upload-stock-document").onclick = uploadStockDocument;
  $("#generate-industry-report").onclick = generateIndustryReport;
  $("#copy-industry-report").onclick = () => copyMarkdown(state.activeIndustryMarkdown, "产业链报告");
  $("#save-trade").onclick = saveTrade;
  $("#generate-attribution").onclick = generateAttribution;
  $("#attribution-trade").onchange = (event) => syncAttributionForTrade(event.target.value);

  if ($("#run-premarket")) $("#run-premarket").onclick = () => startJob("premarket");
  if ($("#run-indexes")) $("#run-indexes").onclick = () => startJob("indexes");
  if ($("#run-industry")) $("#run-industry").onclick = () => startJob("industry");
  if ($("#run-overseas")) $("#run-overseas").onclick = () => startJob("overseas");
  if ($("#stop-job")) $("#stop-job").onclick = stopJob;

  $("#new-conversation").onclick = () => {
    state.activeConversation = null;
    $("#chat-title").textContent = "新的临时对话";
    renderConversations();
    renderMessages([]);
  };
  $("#send-chat").onclick = sendChat;
  $("#chat-input").onkeydown = (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) sendChat();
  };
  $("#save-idea").onclick = saveIdea;

  $("#profile-form").onsubmit = saveProfile;
  $("#profile-style").addEventListener("change", updateProfileEngine);
  $("#delete-key").onclick = deleteKey;
  $("#new-profile").onclick = newProfile;
  $("#save-eastmoney-key").onclick = saveEastmoneyKey;
  $("#delete-eastmoney-key").onclick = deleteEastmoneyKey;

  $("#research-session-select").onchange = (e) => openResearchSession(e.target.value).catch((err) => toast(err.message, true));
  $("#research-session-new").onclick = () => sessionAction($("#research-session-new"), async () => {
    const session = await api("/api/research-sessions", {
      method: "POST",
      body: JSON.stringify({
        module: $("#research-session-module").value,
        subject: $("#research-session-subject").value.trim(),
        title: $("#research-session-title").value.trim(),
        questions: $("#research-session-questions").value.split("\n").map((q) => q.trim()).filter(Boolean),
      }),
    });
    state.research_sessions = await api("/api/research-sessions");
    await openResearchSession(session.id);
    toast("已打开该标的研究，历史记忆已读取");
  });
  $("#research-session-save").onclick = () => sessionAction($("#research-session-save"), async () => {
    await saveResearchQuestions();
    toast("问题清单已保存");
  });
  $("#research-session-send").onclick = sendResearchSessionMessage;
  $("#research-session-input").onkeydown = (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) sendResearchSessionMessage();
  };
  $("#research-session-report").onclick = () => sessionAction($("#research-session-report"), async () => {
    await saveResearchQuestions();
    const s = state.activeResearchSession;
    const request = { session_id: s.id, profile_id: $("#research-session-profile").value, research_mode: "unified" };
    if (s.module === "stock") request.stock_code = s.subject;
    else if (s.module === "industry") request.chain_name = s.subject;
    else request.target_date = s.subject;
    $("#research-session-report-status").textContent = "正在采集并封存资料，随后生成报告…";
    try {
      const run = await startFreshResearch(s.module, request, $("#research-session-report"));
      $("#research-session-report-status").textContent = run.status === "completed_with_gaps"
        ? "报告已生成，存在数据缺口或未回答的问题，请查阅覆盖检查。"
        : "报告已生成并归档。";
      await openResearchSession(s.id);
      if (s.module === "stock") {
        state.stock_reports = await api("/api/stocks/reports");
        renderStockReports();
        await openStockReport(run.report_id);
        switchView("stocks");
      } else if (s.module === "industry") {
        state.industry_reports = await api("/api/industry/reports");
        renderIndustryReports();
        await openIndustryReport(run.report_id);
        switchView("industry");
      } else {
        state.reports = await api("/api/reports");
        renderReports();
        await openReport(Number(run.report_id));
        switchView("reports");
      }
    } catch (error) {
      $("#research-session-report-status").textContent = `生成失败：${error.message}`;
      throw error;
    }
  });
  $("#research-session-upload").onclick = () => {
    const s = state.activeResearchSession;
    if (!s || s.module !== "stock") return toast("请先选择个股研究会话", true);
    $("#stock-code").value = s.subject;
    switchView("stocks");
    toast("上传资料后返回研究会话继续讨论或生成报告");
  };
  $("#research-source-check").onclick = () => sessionAction($("#research-source-check"), async () => {
    $("#research-source-status").textContent = "正在检查 MCP 连接…";
    const result = await api("/api/datasources/check", { method: "POST", body: "{}" });
    $("#research-source-status").textContent = result.map((x) => `${x.name}：${x.status}${x.detail ? `（${x.detail}）` : ""}`).join("；");
  });
  bindBacktestEvents();
}

const BT_COLORS = ["#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed"];

async function loadBacktestTemplates() {
  try {
    const data = await api("/api/backtest/templates");
    state.backtestMeta = data;
    if (!state.backtestQueue) {
      state.backtestQueue = (data.templates || []).slice(0, 3).map((t) => ({ ...t }));
    }
    const sel = $("#bt-nl-profile");
    if (sel && state.profiles?.length) {
      sel.innerHTML = '<option value="">离线快速解析（零延迟）</option>' + state.profiles
        .filter((p) => p.enabled)
        .map((p) => `<option value="${esc(p.id)}">AI 编译：${esc(p.name)}</option>`)
        .join("");
    }
    if ($("#bt-spec-json") && !$("#bt-spec-json").value.trim() && data.templates?.length) {
      $("#bt-spec-json").value = JSON.stringify(data.templates[1] || data.templates[0], null, 2);
    }
    renderBacktestTemplates();
    renderBacktestQueue();
  } catch (err) {
    toast(`加载策略模板失败：${err.message}`, true);
  }
}

function renderBacktestTemplates() {
  const box = $("#bt-tpl-list");
  if (!box || !state.backtestMeta) return;
  const templates = state.backtestMeta.templates || [];
  const saved = state.backtestMeta.saved_strategies || [];
  const items = [
    ...templates.map((t) => ({ id: t.id, name: t.name, desc: t.description || "", spec: t, saved: false })),
    ...saved.map((s) => ({ id: s.id, name: s.name, desc: s.description || "", spec: s.spec, saved: true })),
  ];
  box.innerHTML = items.map((it, idx) => `
    <div class="bt-tpl-item">
      <div class="bt-tpl-top">
        <b>${it.saved ? "★ " : ""}${esc(it.name)}</b>
        <div>
          <button class="link-btn" data-bt-load="${idx}">编辑</button>
          <button class="link-btn" data-bt-add="${idx}">＋PK</button>
          ${it.saved ? `<button class="link-btn danger" data-bt-del="${esc(it.id)}">删</button>` : ""}
        </div>
      </div>
      <small class="muted">${esc(it.desc.slice(0, 80))}</small>
    </div>
  `).join("");
  $$("#bt-tpl-list [data-bt-load]").forEach((btn) => {
    btn.onclick = () => {
      const it = items[Number(btn.dataset.btLoad)];
      if (it && $("#bt-spec-json")) $("#bt-spec-json").value = JSON.stringify(it.spec, null, 2);
    };
  });
  $$("#bt-tpl-list [data-bt-add]").forEach((btn) => {
    btn.onclick = () => {
      const it = items[Number(btn.dataset.btAdd)];
      if (!it) return;
      state.backtestQueue = state.backtestQueue || [];
      if (state.backtestQueue.length >= 5) return toast("单次最多同图对比 5 条策略", true);
      state.backtestQueue.push({ ...it.spec });
      renderBacktestQueue();
      toast(`已加入 PK 队列：${it.name}`);
    };
  });
  $$("#bt-tpl-list [data-bt-del]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const res = await api(`/api/backtest/strategies/${btn.dataset.btDel}`, { method: "DELETE" });
        state.backtestMeta.saved_strategies = res.saved_strategies || [];
        renderBacktestTemplates();
        toast("已删除自定义策略");
      } catch (err) {
        toast(err.message, true);
      }
    };
  });
}

function renderBacktestQueue() {
  const bar = $("#bt-queue-bar");
  const queue = state.backtestQueue || [];
  if ($("#bt-queue-count")) $("#bt-queue-count").textContent = String(queue.length);
  if (!bar) return;
  bar.innerHTML = queue.length
    ? queue.map((sp, i) => `
        <span class="bt-queue-chip" style="border-color:${BT_COLORS[i % BT_COLORS.length]};">
          <i class="bt-legend-dot" style="background:${BT_COLORS[i % BT_COLORS.length]};"></i>
          ${esc(sp.name || `策略${i + 1}`)}
          <button data-bt-rm="${i}" title="移出队列">×</button>
        </span>
      `).join("")
    : '<span class="muted">PK 队列为空：将直接运行左侧编辑器中的单个策略，或从模板列表点「＋PK」添加多策略对比。</span>';
  $$("#bt-queue-bar [data-bt-rm]").forEach((btn) => {
    btn.onclick = () => {
      state.backtestQueue.splice(Number(btn.dataset.btRm), 1);
      renderBacktestQueue();
    };
  });
}

function renderBacktestSvgChart(results) {
  const wrap = $("#bt-chart-wrap");
  if (!wrap) return;
  const valid = results.filter((r) => r.curve && r.curve.dates && r.curve.dates.length >= 2);
  if (!valid.length) {
    wrap.innerHTML = '<div class="empty-state"><b>无有效净值曲线可渲染</b></div>';
    return;
  }
  const allDates = [...new Set(valid.flatMap((r) => r.curve.dates))].sort();
  const dateIdx = new Map(allDates.map((d, i) => [d, i]));
  const allVals = valid.flatMap((r) => [...r.curve.nav, ...(r.curve.benchmark_nav || [])]).filter((v) => Number.isFinite(v));
  const minV = Math.min(...allVals, 0.95);
  const maxV = Math.max(...allVals, 1.05);
  const padV = (maxV - minV) * 0.08 || 0.1;
  const lo = minV - padV;
  const hi = maxV + padV;
  const W = 860, H = 300, ML = 50, MR = 20, MT = 16, MB = 28;
  const PW = W - ML - MR, PH = H - MT - MB;
  const xOf = (d) => ML + ((dateIdx.get(d) || 0) / Math.max(1, allDates.length - 1)) * PW;
  const yOf = (v) => MT + (1 - (v - lo) / Math.max(1e-6, hi - lo)) * PH;

  const gridLines = [0, 0.25, 0.5, 0.75, 1].map((t) => {
    const val = lo + (hi - lo) * t;
    const y = yOf(val);
    return `<line x1="${ML}" y1="${y.toFixed(1)}" x2="${W - MR}" y2="${y.toFixed(1)}" stroke="#e2e8f0" stroke-dasharray="3,3"/>
            <text x="${ML - 6}" y="${(y + 4).toFixed(1)}" text-anchor="end" font-size="10.5" fill="#64748b">${val.toFixed(2)}</text>`;
  }).join("");

  const benchRef = valid[0].curve;
  const benchArr = Array.isArray(benchRef.benchmark_nav) ? benchRef.benchmark_nav : [];
  const validBenchPts = benchRef.dates
    .map((d, i) => (Number.isFinite(benchArr[i]) ? `${xOf(d).toFixed(1)},${yOf(benchArr[i]).toFixed(1)}` : null))
    .filter(Boolean);
  const hasBench = validBenchPts.length >= 2;
  const benchPath = hasBench
    ? `<polyline fill="none" stroke="#94a3b8" stroke-width="1.6" stroke-dasharray="5,4" points="${validBenchPts.join(" ")}"/>`
    : "";

  const lines = valid.map((r, idx) => {
    const color = BT_COLORS[idx % BT_COLORS.length];
    const pts = r.curve.dates.map((d, i) => `${xOf(d).toFixed(1)},${yOf(r.curve.nav[i]).toFixed(1)}`).join(" ");
    return `<polyline fill="none" stroke="${color}" stroke-width="2.2" points="${pts}"/>`;
  }).join("");

  const xTicks = [0, Math.floor(allDates.length / 2), allDates.length - 1].map((i) => {
    const d = allDates[i];
    return `<text x="${xOf(d).toFixed(1)}" y="${H - 8}" text-anchor="middle" font-size="10.5" fill="#64748b">${esc(d)}</text>`;
  }).join("");

  const lastBenchVal = [...benchArr].reverse().find((v) => Number.isFinite(v));
  const legend = [
    ...valid.map((r, i) => `<span class="bt-legend-item"><i class="bt-legend-dot" style="background:${BT_COLORS[i % BT_COLORS.length]};"></i><b>${esc(r.name)}</b> (${r.curve.nav[r.curve.nav.length - 1].toFixed(3)})</span>`),
    hasBench && Number.isFinite(lastBenchVal)
      ? `<span class="bt-legend-item"><i class="bt-legend-dot" style="background:#94a3b8;"></i>${esc(benchRef.benchmark_name || "沪深300")}基准 (${lastBenchVal.toFixed(3)})</span>`
      : `<span class="bt-legend-item"><i class="bt-legend-dot" style="background:#cbd5e1;"></i>无有效基准曲线</span>`,
  ].join("");

  wrap.innerHTML = `<div class="bt-legend">${legend}</div>
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;">${gridLines}${benchPath}${lines}${xTicks}</svg>`;
}

function renderBacktestRebalances(index) {
  const results = state.lastBacktestResults || [];
  const r = results[index] || results[0];
  const tbody = $("#bt-rebal-tbody");
  if (!tbody) return;
  const rows = (r && r.rebalances) || [];
  tbody.innerHTML = rows.length
    ? [...rows].reverse().map((rb) => {
        const holds = (rb.holdings || []).map((h) => `${h.name}(${h.weight_pct}%)`).join("、") || "空仓";
        return `<tr>
          <td><small>${esc(rb.signal_date)} → <b>${esc(rb.exec_date)}</b></small></td>
          <td>${rb.turnover_pct}%</td>
          <td>${esc(holds)}</td>
          <td>${rb.cash_pct}%</td>
          <td><small class="muted">${esc(rb.note || "")}</small></td>
        </tr>`;
      }).join("")
    : '<tr><td colspan="5" class="muted">无调仓记录</td></tr>';
}

function renderBacktestAuditPanel(results) {
  const host = $("#bt-audit-panel");
  if (!host) return;
  const blocks = (results || []).map((r) => {
    if (r.error) return "";
    const warns = Array.isArray(r.warnings) ? r.warnings : [];
    const blocked = Array.isArray(r.blocked_orders) ? r.blocked_orders : [];
    const blockedCount = r.blocked_orders_count || blocked.length || 0;
    const metaTags = [
      `复权口径：${r.adjustment_method || "未标注"}`,
      `执行口径：${r.execution_convention || r.execution_mode || "T+1"}`,
      `交易日数：${(r.metrics && r.metrics.trading_days) ?? "—"}`,
      `拦截单：${blockedCount} 笔`,
    ].map((t) => `<span class="tag" style="margin-right:6px;">${esc(t)}</span>`).join("");
    const warnHtml = warns.length
      ? `<div style="margin-top:6px;font-size:12px;color:#b45309;"><b>回测提示：</b>${warns.map((w) => esc(w)).join("；")}</div>`
      : "";
    const blockedHtml = blocked.length
      ? `<details style="margin-top:6px;">
          <summary style="cursor:pointer;font-size:12px;color:#991b1b;">查看被拦截订单明细（共 ${blockedCount} 笔，展示最近 ${blocked.length} 笔）</summary>
          <div class="table-wrap" style="max-height:180px;overflow-y:auto;margin-top:6px;">
            <table class="ov-table compact">
              <thead><tr><th>执行日</th><th>代码</th><th>方向</th><th>拦截原因</th></tr></thead>
              <tbody>${blocked.map((b) => `<tr><td>${esc(b.date)}</td><td>${esc(b.code)}</td><td>${esc(b.side === "buy" ? "买入" : "卖出")}</td><td>${esc(b.reason)}</td></tr>`).join("")}</tbody>
            </table>
          </div>
        </details>`
      : "";
    return `<div style="padding:8px 10px;border:1px solid #e2e8f0;border-radius:8px;margin-bottom:8px;background:#f8fafc;">
      <div style="font-size:12.5px;margin-bottom:4px;"><b>${esc(r.name)}</b> · 口径与风控审计</div>
      <div>${metaTags}</div>
      ${warnHtml}
      ${blockedHtml}
    </div>`;
  }).filter(Boolean).join("");
  host.innerHTML = blocks;
}

async function runBacktestAction() {
  const btn = $("#bt-run-btn");
  let strategies = [...(state.backtestQueue || [])];
  if (!strategies.length) {
    try {
      strategies = [JSON.parse($("#bt-spec-json").value)];
    } catch (err) {
      return toast(`策略 JSON 格式有误：${err.message}`, true);
    }
  }
  btn.disabled = true;
  btn.textContent = "正在运行严格 T+1 回测…";
  try {
    const res = await api("/api/backtest/run", {
      method: "POST",
      body: JSON.stringify({
        strategies,
        start_date: $("#bt-start-date")?.value || "",
        end_date: $("#bt-end-date")?.value || "",
      }),
    });
    const results = res.results || [];
    state.lastBacktestResults = results;
    if ($("#bt-bias-notice") && res.bias_notice) $("#bt-bias-notice").textContent = res.bias_notice;
    renderBacktestSvgChart(results);
    const fmtOrDash = (val, signed = true, suffix = "%") => {
      if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
      return signed ? fmtSigned(val, 2, suffix) : `${Number(val).toFixed(2)}${suffix}`;
    };
    $("#bt-metrics-tbody").innerHTML = results.map((r, idx) => {
      if (r.error) return `<tr><td><b>${esc(r.name)}</b></td><td colspan="10" class="c-down">${esc(r.error)}</td></tr>`;
      const m = r.metrics || {};
      const retCls = m.total_return_pct == null ? "" : (m.total_return_pct >= 0 ? "c-up" : "c-down");
      const cagrCls = m.cagr_pct == null ? "" : (m.cagr_pct >= 0 ? "c-up" : "c-down");
      const exCls = m.excess_return_pct == null ? "" : (m.excess_return_pct >= 0 ? "c-up" : "c-down");
      const mddText = m.max_drawdown_pct != null ? fmtSigned(m.max_drawdown_pct, 2, "%") : "—";
      const mddPeriod = m.max_drawdown_period ? esc(m.max_drawdown_period) : "—";
      const stampDrag = m.stamp_duty_drag_pct != null ? m.stamp_duty_drag_pct : 0;
      const blockedCnt = r.blocked_orders_count || 0;
      return `<tr>
        <td><i class="bt-legend-dot" style="background:${BT_COLORS[idx % BT_COLORS.length]};margin-right:5px;"></i><b>${esc(r.name)}</b></td>
        <td class="${retCls}"><b>${fmtOrDash(m.total_return_pct, true, "%")}</b></td>
        <td class="${cagrCls}">${fmtOrDash(m.cagr_pct, true, "%")}</td>
        <td class="${exCls}">${fmtOrDash(m.excess_return_pct, true, "%")}</td>
        <td>${m.sharpe != null ? m.sharpe : "—"}</td>
        <td class="${(m.max_drawdown_pct || 0) < 0 ? "c-down" : ""}">${mddText}<br><small class="muted">${mddPeriod}</small></td>
        <td>${m.win_rate_60d_pct != null ? m.win_rate_60d_pct + "%" : "—"}</td>
        <td>${m.win_rate_120d_pct != null ? m.win_rate_120d_pct + "%" : "—"}</td>
        <td>${m.avg_cash_pct != null ? m.avg_cash_pct + "%" : "—"}</td>
        <td><small>${m.ann_turnover_pct != null ? m.ann_turnover_pct + "%" : "—"} / -${m.total_fee_drag_pct ?? 0}% / 税-${stampDrag}%</small></td>
        <td>${blockedCnt > 0 ? `<span class="c-down"><b>${blockedCnt}</b></span>` : "0"}</td>
      </tr>`;
    }).join("");
    renderBacktestAuditPanel(results);
    const sel = $("#bt-rebal-select");
    if (sel) {
      sel.innerHTML = results.map((r, i) => `<option value="${i}">${esc(r.name)}（${r.rebalance_count || 0}次调仓）</option>`).join("");
      sel.onchange = () => renderBacktestRebalances(Number(sel.value));
    }
    renderBacktestRebalances(0);
    toast(`回测完成：已对比 ${results.length} 条策略`);
  } catch (err) {
    toast(`回测失败：${err.message}`, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "⚡ 运行多策略同图回测";
  }
}

function bindBacktestEvents() {
  if ($("#bt-nl-parse")) {
    $("#bt-nl-parse").onclick = async () => {
      const text = ($("#bt-nl-input")?.value || "").trim();
      if (!text) return toast("请先输入一句中文策略描述", true);
      try {
        const res = await api("/api/backtest/parse-nl", {
          method: "POST",
          body: JSON.stringify({ text, profile_id: $("#bt-nl-profile")?.value || "" }),
        });
        $("#bt-spec-json").value = JSON.stringify(res.spec, null, 2);
        const warnEl = $("#bt-nl-warnings");
        const warns = Array.isArray(res.unparsed_warnings) ? res.unparsed_warnings : [];
        if (warnEl) {
          if (warns.length) {
            warnEl.hidden = false;
            warnEl.textContent = `解析提醒：${warns.join("；")}`;
          } else {
            warnEl.hidden = true;
            warnEl.textContent = "";
          }
        }
        toast(warns.length ? `已编译（含 ${warns.length} 条解析提醒，请核对 JSON）` : `已解析为标准策略规则（编译器：${res.compiler}）`);
      } catch (err) {
        toast(err.message, true);
      }
    };
  }
  if ($("#bt-add-queue")) {
    $("#bt-add-queue").onclick = () => {
      try {
        const sp = JSON.parse($("#bt-spec-json").value);
        state.backtestQueue = state.backtestQueue || [];
        if (state.backtestQueue.length >= 5) return toast("单次最多同图对比 5 条策略", true);
        state.backtestQueue.push(sp);
        renderBacktestQueue();
        toast(`已加入 PK 队列：${sp.name || "自定义策略"}`);
      } catch (err) {
        toast(`策略 JSON 格式有误：${err.message}`, true);
      }
    };
  }
  if ($("#bt-save-strategy")) {
    $("#bt-save-strategy").onclick = async () => {
      try {
        const sp = JSON.parse($("#bt-spec-json").value);
        const res = await api("/api/backtest/strategies", { method: "POST", body: JSON.stringify({ name: sp.name, description: sp.description || "", spec: sp }) });
        if (state.backtestMeta) state.backtestMeta.saved_strategies = res.saved_strategies || [];
        renderBacktestTemplates();
        toast(`策略「${res.item?.name}」已保存到本地策略库`);
      } catch (err) {
        toast(err.message, true);
      }
    };
  }
  if ($("#bt-run-btn")) $("#bt-run-btn").onclick = runBacktestAction;
  if ($("#bt-clear-queue")) {
    $("#bt-clear-queue").onclick = () => {
      state.backtestQueue = [];
      renderBacktestQueue();
    };
  }
  if ($("#bt-load-default-pk")) {
    $("#bt-load-default-pk").onclick = () => {
      if (!state.backtestMeta) return loadBacktestTemplates();
      state.backtestQueue = (state.backtestMeta.templates || []).slice(0, 3).map((t) => ({ ...t }));
      renderBacktestQueue();
    };
  }
}

async function boot() {
  bindEvents();
  if (!$("#trade-date").value) $("#trade-date").value = todayShanghaiDate();
  if ($("#cat-date") && !$("#cat-date").value) $("#cat-date").value = todayShanghaiDate();
  const initialHash = window.location.hash.replace(/^#/, "");
  if (viewMeta[initialHash]) switchView(initialHash, false);
  else switchView("overview", false);
  try {
    const data = await api("/api/bootstrap");
    Object.assign(state, data);
    state.stock_reports = data.stock_reports || [];
    state.industry_reports = data.industry_reports || [];
    state.trades = data.trades || [];
    state.attributions = data.attributions || [];
    renderPipeline();
    renderDataSource();
    renderReports();
    renderStockReports();
    renderIndustryReports();
    renderAttributionView();
    renderProfiles();
    renderResearchSessions();
    renderConversations();
    renderIdeas();
    if (state.stock_reports.length) openStockReport(state.stock_reports[0].id);
    if (state.industry_reports.length) openIndustryReport(state.industry_reports[0].id);
    if (state.attributions.length) openAttribution(state.attributions[0].id);
    loadOverview(false);
    window._pipelineTimer = setInterval(() => refreshPipeline(false), 2000);
  } catch (error) {
    toast(error.message, true);
  }
}

boot();
