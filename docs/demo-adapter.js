/* GitHub Pages static demo adapter: zero backend traffic, BYOK local deployment guide. */
(function () {
  const DEMO_READONLY_MSG =
    "当前为 GitHub Pages 纯静态公开演示版（不调用作者模型与数据接口）。请点击顶部「GitHub 部署」克隆到本地并配置您自己的 API Key 与数据源。";
  let snapshotPromise = null;
  let store = null;

  async function ensureStore() {
    if (store) return store;
    if (!snapshotPromise) {
      snapshotPromise = window._nativeFetch("./demo_data/snapshot.json").then((r) => r.json());
    }
    const raw = await snapshotPromise;
    store = JSON.parse(JSON.stringify(raw));
    return store;
  }

  function jsonResponse(payload, status = 200) {
    return new Response(JSON.stringify(payload), {
      status,
      headers: { "Content-Type": "application/json; charset=utf-8" },
    });
  }

  function recomputePortfolio(s) {
    const items = s.overview.portfolio.items || [];
    const roleBreakdown = {};
    const factorBreakdown = {};
    let total = 0;
    for (const item of items) {
      const w = Number(item.target_weight_pct || 0);
      total += w;
      roleBreakdown[item.portfolio_role] = (roleBreakdown[item.portfolio_role] || 0) + w;
      if (w > 0) {
        const f = item.factor_tag || "未分类";
        factorBreakdown[f] = (factorBreakdown[f] || 0) + w;
      }
    }
    const warnings = [];
    for (const [f, w] of Object.entries(factorBreakdown)) {
      if (total > 0 && w / total >= 0.45 && w >= 25) {
        warnings.push(`单一因子「${f}」目标权重 ${w.toFixed(0)}%（占组合 ${(w / total * 100).toFixed(0)}%），存在集中暴露风险`);
      }
    }
    s.overview.portfolio.total_weight_pct = Number(total.toFixed(1));
    s.overview.portfolio.role_breakdown = roleBreakdown;
    s.overview.portfolio.factor_breakdown = factorBreakdown;
    s.overview.portfolio.risk_warnings = warnings;
  }

  window._nativeFetch = window.fetch.bind(window);
  window.fetch = async function (input, init = {}) {
    const urlStr = typeof input === "string" ? input : input.url;
    if (!urlStr || !urlStr.startsWith("/api/")) {
      return window._nativeFetch(input, init);
    }

    const method = String(init.method || "GET").toUpperCase();
    const path = urlStr.split("?")[0];
    const s = await ensureStore();
    let body = {};
    if (init.body && typeof init.body === "string") {
      try {
        body = JSON.parse(init.body);
      } catch {
        body = {};
      }
    }

    if (method === "GET") {
      if (path === "/api/bootstrap") {
        return jsonResponse({
          reports: s.reports,
          profiles: s.profiles,
          research_sessions: [],
          stock_reports: s.stock_reports,
          industry_reports: s.industry_reports,
          trades: [],
          attributions: [],
          conversations: [],
          ideas: s.ideas,
          pipeline: {
            indexes_batches: { completed: 1, total: 1, stale: 0 },
            industry_batches: { completed: 11, total: 11, stale: 0 },
            overseas_batches: { completed: 6, total: 6, stale: 0 },
            geopolitics_batches: { completed: 1, total: 1, stale: 0 },
            jobs: [],
          },
          datasources: { eastmoney: { key_present: false } },
          settings: { report_profile_id: "agy-local" },
          research_runs: [],
        });
      }
      if (path === "/api/pipeline") {
        return jsonResponse({
          pipeline: {
            indexes_batches: { completed: 1, total: 1, stale: 0 },
            industry_batches: { completed: 11, total: 11, stale: 0 },
            overseas_batches: { completed: 6, total: 6, stale: 0 },
            geopolitics_batches: { completed: 1, total: 1, stale: 0 },
            jobs: [],
          },
          datasources: { eastmoney: { key_present: false } },
          research_runs: [],
        });
      }
      if (path === "/api/overview") return jsonResponse(s.overview);
      if (path === "/api/etf/status") {
        return jsonResponse({
          online: true,
          url: s.public_etf_url,
          embed_url: s.public_etf_url,
          detail: "public static GitHub Pages",
        });
      }
      if (path === "/api/reports") return jsonResponse(s.reports);
      const repMatch = path.match(/^\/api\/reports\/(\d+)$/);
      if (repMatch) {
        const found = s.reports.find((r) => String(r.id) === repMatch[1]);
        return found ? jsonResponse(found) : jsonResponse({ error: "报告不存在" }, 404);
      }
      if (path === "/api/stocks/reports") return jsonResponse(s.stock_reports);
      const stockMatch = path.match(/^\/api\/stocks\/reports\/([\w-]+)$/);
      if (stockMatch) {
        const found = s.stock_reports.find((r) => r.id === stockMatch[1]);
        return found ? jsonResponse(found) : jsonResponse({ error: "个股报告不存在" }, 404);
      }
      if (path === "/api/industry/reports") return jsonResponse(s.industry_reports);
      const indMatch = path.match(/^\/api\/industry\/reports\/([\w-]+)$/);
      if (indMatch) {
        const found = s.industry_reports.find((r) => r.id === indMatch[1]);
        return found ? jsonResponse(found) : jsonResponse({ error: "产业链报告不存在" }, 404);
      }
      if (path === "/api/ideas") return jsonResponse(s.ideas);
      if (path === "/api/profiles") return jsonResponse(s.profiles);
      if (path === "/api/catalysts") return jsonResponse(s.overview.catalysts);
      if (path === "/api/watchlist") return jsonResponse(s.overview.portfolio.items);
      if (path === "/api/briefings") return jsonResponse(s.overview.briefings || []);
      return jsonResponse({});
    }

    // Allow harmless in-browser interactive tryout for OMO, briefings, catalysts, watchlist & ideas (resets on refresh)
    if (path === "/api/overview/omo" && method === "POST") {
      const inj = Number(body.injection_yi || 0);
      const mat = Number(body.maturity_yi || 0);
      const net = Number((inj - mat).toFixed(1));
      if (!s.overview.macro.broad_macro) s.overview.macro.broad_macro = {};
      s.overview.macro.broad_macro.pboc_omo = {
        date: body.date || "2026-12-18",
        injection_yi: inj,
        maturity_yi: mat,
        net_injection_yi: net,
        rate_pct: body.rate_pct ?? 1.4,
        source: "静态演示态内存校准（刷新还原）",
      };
      return jsonResponse({ ok: true, pboc_omo: s.overview.macro.broad_macro.pboc_omo });
    }
    if (path === "/api/briefings" && method === "POST") {
      if (!Array.isArray(s.overview.briefings)) s.overview.briefings = [];
      const text = String(body.content_text || (body.filename ? `【静态演示态】已模拟解析文件：${body.filename}` : "")).trim();
      const item = {
        id: `demo-brief-${Date.now()}`,
        title: body.title || body.filename || "自定义研报资料（演示态）",
        category: body.category || "宏观研报",
        source: body.source || "演示态投喂",
        source_date: body.source_date || "2026-12-18",
        enabled: true,
        char_count: text.length,
        content_text: text,
      };
      s.overview.briefings.unshift(item);
      return jsonResponse({ item, briefings: s.overview.briefings }, 201);
    }
    const briefMatch = path.match(/^\/api\/briefings\/([\w-]+)$/);
    if (briefMatch && method === "PUT") {
      s.overview.briefings = (s.overview.briefings || []).map((b) =>
        b.id === briefMatch[1] ? { ...b, ...body } : b
      );
      return jsonResponse({ briefings: s.overview.briefings });
    }
    if (briefMatch && method === "DELETE") {
      s.overview.briefings = (s.overview.briefings || []).filter((b) => b.id !== briefMatch[1]);
      return jsonResponse({ deleted: true, briefings: s.overview.briefings });
    }
    if (path === "/api/catalysts" && method === "POST") {
      const item = {
        id: `demo-cat-${Date.now()}`,
        event_date: body.event_date || "2027-02-15",
        stock_code: (body.stock_code || "").toUpperCase(),
        stock_name: body.stock_name || "",
        category: body.category || "财报/业绩",
        title: body.title || "自定义催化节点（演示态）",
        impact: body.impact || "neutral",
        verification_note: body.verification_note || "",
        status: "pending",
      };
      s.overview.catalysts.unshift(item);
      return jsonResponse({ item, catalysts: s.overview.catalysts }, 201);
    }
    const catPut = path.match(/^\/api\/catalysts\/([\w-]+)$/);
    if (catPut && method === "PUT") {
      s.overview.catalysts = s.overview.catalysts.map((c) => (c.id === catPut[1] ? { ...c, ...body } : c));
      return jsonResponse({ catalysts: s.overview.catalysts });
    }
    if (catPut && method === "DELETE") {
      s.overview.catalysts = s.overview.catalysts.filter((c) => c.id !== catPut[1]);
      return jsonResponse({ deleted: true, catalysts: s.overview.catalysts });
    }
    if (path === "/api/watchlist" && method === "POST") {
      const code = String(body.stock_code || "").toUpperCase();
      const idx = s.overview.portfolio.items.findIndex((i) => i.stock_code === code);
      const item = {
        id: `demo-wl-${Date.now()}`,
        stock_code: code,
        stock_name: body.stock_name || code,
        portfolio_role: body.portfolio_role || "观察池",
        target_weight_pct: Number(body.target_weight_pct || 0),
        factor_tag: body.factor_tag || "",
        core_thesis: body.core_thesis || "",
        valuation_zone: body.valuation_zone || "",
        invalidation_line: body.invalidation_line || "",
        latest_report_id: null,
        latest_report_date: "",
      };
      if (idx >= 0) s.overview.portfolio.items[idx] = { ...s.overview.portfolio.items[idx], ...item };
      else s.overview.portfolio.items.push(item);
      recomputePortfolio(s);
      return jsonResponse({ item, watchlist: s.overview.portfolio.items }, 201);
    }
    const wlDel = path.match(/^\/api\/watchlist\/([\w.-]+)$/);
    if (wlDel && method === "DELETE") {
      s.overview.portfolio.items = s.overview.portfolio.items.filter((i) => i.id !== wlDel[1] && i.stock_code !== wlDel[1]);
      recomputePortfolio(s);
      return jsonResponse({ deleted: true, watchlist: s.overview.portfolio.items });
    }
    if (path === "/api/ideas" && method === "POST") {
      const tags = typeof body.tags === "string" ? body.tags.split(",").map((x) => x.trim()).filter(Boolean) : body.tags || [];
      const item = {
        id: Date.now(),
        title: body.title || "演示观点",
        content: body.content || "",
        tags,
        status: "active",
        conviction: Number(body.conviction || 3),
        time_horizon: body.time_horizon || "中期",
        updated_at: new Date().toISOString().slice(0, 10),
      };
      s.ideas.unshift(item);
      return jsonResponse(item, 201);
    }

    // Block all LLM/API/key mutations with clear BYOK explanation (zero author API usage)
    return jsonResponse({ error: DEMO_READONLY_MSG }, 403);
  };
})();
