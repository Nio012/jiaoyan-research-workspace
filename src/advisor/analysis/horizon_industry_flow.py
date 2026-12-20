from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

# 55 行业（申万/东财行业名称关键词） -> etf_flow.db 中的行业主题/风格 ETF 分组映射
# 优先匹配具体子主题，以便把 20D/60D/120D 交易所硬申赎资金精准映射到具体行业
INDUSTRY_TO_ETF_SPECS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("半导体/芯片", ("半导体", "集成电路", "芯片", "存储", "晶圆"), ("588200", "512480", "512760")),
    ("通信/算力", ("通信设备", "通信服务", "通信", "光模块", "光通信", "算力", "电信", "运营商"), ("515880", "515050")),
    ("计算机/AI", ("软件开发", "互联网服务", "计算机设备", "计算机", "人工智能", "AI", "信创", "数据"), ("512720", "515980", "515000")),
    ("电子/元件", ("消费电子", "电子元件", "光学光电子", "电子化学品", "PCB", "面板", "电子"), ("515000", "512480", "515880")),
    ("传媒/游戏", ("文化传媒", "游戏", "影视", "传媒"), ("512980",)),
    ("机器人/自动化", ("通用设备", "专用设备", "自动化设备", "仪器仪表", "电机", "机械", "机器人", "工控"), ("562500",)),
    ("光伏/风电/电网", ("光伏设备", "光伏", "风电设备", "风电", "电网设备", "电网", "电源设备", "电力设备", "储能"), ("515790", "516160")),
    ("电池/新能源车", ("电池", "锂电", "能源金属", "新能源车", "汽车整车", "汽车零部件", "汽车服务", "汽车", "汽配"), ("515030", "516110", "516160")),
    ("国防军工", ("航天航空", "船舶制造", "国防军工", "军工", "航空", "航发"), ("512660", "512710")),
    ("医药医疗", ("医疗器械", "医疗服务", "化学制药", "生物制品", "医药商业", "创新药", "CXO", "医药", "医疗"), ("512170", "512010", "512290")),
    ("中药", ("中药",), ("560080", "512010")),
    ("煤炭", ("煤炭行业", "煤炭"), ("515220",)),
    ("有色/贵金属", ("有色金属", "小金属", "贵金属", "黄金", "铜", "铝", "稀土", "有色"), ("512400", "518880")),
    ("化工", ("化学制品", "化学原料", "化学纤维", "塑料制品", "橡胶制品", "农化制品", "基础化工", "石油", "石化", "化工", "化肥"), ("516020",)),
    ("钢铁", ("钢铁行业", "钢铁"), ("515210",)),
    ("房地产", ("房地产开发", "房地产服务", "房地产", "地产"), ("512200",)),
    ("基建/建材", ("工程建设", "水泥建材", "装修建材", "工程机械", "工程咨询", "建筑", "建材", "基建"), ("516970",)),
    ("白酒/食品饮料", ("白酒", "酿酒行业", "酿酒", "食品饮料", "商业百货", "美容护理", "家电行业", "家电", "家用轻工", "食品", "商贸零售", "零售", "免税", "旅游"), ("512690", "515170", "510150")),
    ("券商/非银", ("证券", "券商", "多元金融", "保险", "非银"), ("512880", "512000", "512070")),
    ("银行", ("银行",), ("512800",)),
    ("红利/公用交通", ("电力行业", "电力", "燃气", "公用事业", "铁路", "公路", "高速", "港口", "航运", "交运", "物流", "水电", "核电"), ("510880", "512890", "515950")),
)


def default_etf_db_path(project_root: Path | None = None) -> Path | None:
    env_path = os.environ.get("ETF_FLOW_DB_PATH", "").strip()
    if env_path:
        p = Path(env_path)
        return p if p.is_file() else None
    candidates: list[Path] = []
    if project_root is not None:
        candidates.append(project_root.parent / "etf_flow_dashboard" / "data" / "etf_flow.db")
    candidates.append(Path(__file__).resolve().parents[4] / "etf_flow_dashboard" / "data" / "etf_flow.db")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def match_industry_etf_spec(industry_name: str) -> tuple[str, tuple[str, ...]] | None:
    name = str(industry_name or "").strip()
    if not name:
        return None
    for group_name, keywords, codes in INDUSTRY_TO_ETF_SPECS:
        if any(kw in name or name in kw for kw in keywords):
            return group_name, codes
    return None


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _compound_return_pct(closes: list[float], window: int) -> float | None:
    if len(closes) < 2:
        return None
    if len(closes) <= window:
        base = closes[0]
    else:
        base = closes[-window - 1]
    latest = closes[-1]
    if base <= 0:
        return None
    return round((latest / base - 1.0) * 100.0, 2)


def _max_drawdown_pct(closes: list[float]) -> float | None:
    if len(closes) < 2:
        return None
    peak = closes[0]
    mdd = 0.0
    for c in closes:
        if c > peak:
            peak = c
        if peak > 0:
            dd = (c / peak - 1.0) * 100.0
            if dd < mdd:
                mdd = dd
    return round(mdd, 2)


def _drawdown_from_high_pct(closes: list[float]) -> float | None:
    if not closes:
        return None
    hi = max(closes)
    if hi <= 0:
        return None
    return round((closes[-1] / hi - 1.0) * 100.0, 2)


def _percentile_rank(series: list[float], value: float) -> float | None:
    valid = [x for x in series if x is not None and x > 0]
    if len(valid) < 5 or value is None or value <= 0:
        return None
    below = sum(1 for x in valid if x <= value)
    return round(below / len(valid) * 100.0, 1)


def compute_etf_multi_horizon_flows(
    etf_db_path: Path | None = None,
    *,
    project_root: Path | None = None,
    windows: tuple[int, ...] = (5, 20, 60, 120),
) -> dict[str, Any]:
    """从本地 etf_flow.db 毫秒级计算宽基/行业主题 ETF 及各行业映射组的 5D/20D/60D/120D 净申赎与基准指数收益。"""
    db_path = etf_db_path or default_etf_db_path(project_root)
    if db_path is None or not db_path.is_file():
        return {"available": False, "as_of": "", "benchmark_hs300": {}, "groups": {}, "category_summary": {}}

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        # 1. 基准沪深 300 近 150 日收盘序列，用于计算全市场行业 20D/60D/120D 超额收益 RS
        idx_rows = conn.execute(
            "SELECT trade_date, close FROM index_daily WHERE code='sh000300' ORDER BY trade_date DESC LIMIT 160"
        ).fetchall()
        idx_rows = list(reversed(idx_rows))
        idx_closes = [float(r["close"]) for r in idx_rows if r["close"]]
        idx_as_of = str(idx_rows[-1]["trade_date"]) if idx_rows else ""
        hs300_ret = {f"{w}d": _compound_return_pct(idx_closes, w) for w in windows}

        # 2. 读取全部 ETF 元信息与近 140 个交易日份额/净值明细
        meta_rows = conn.execute("SELECT code, name, category, sub_category FROM etf_meta").fetchall()
        meta_by_code = {str(r["code"]): dict(r) for r in meta_rows}
        dates = [
            str(r["trade_date"])
            for r in conn.execute(
                "SELECT DISTINCT trade_date FROM etf_daily ORDER BY trade_date DESC LIMIT 140"
            ).fetchall()
        ]
        if not dates:
            return {"available": False, "as_of": idx_as_of, "benchmark_hs300": hs300_ret, "groups": {}, "category_summary": {}}
        min_date = dates[-1]
        latest_date = dates[0]

        daily_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(etf_daily)").fetchall()}
        has_acc_nav = "acc_nav" in daily_cols
        select_cols = "code, trade_date, shares, nav, acc_nav, aum" if has_acc_nav else "code, trade_date, shares, nav, aum"
        daily_rows = conn.execute(
            f"""SELECT {select_cols}
                FROM etf_daily
                WHERE trade_date >= ?
                ORDER BY code ASC, trade_date ASC""",
            (min_date,),
        ).fetchall()

        series_by_code: dict[str, list[dict[str, Any]]] = {}
        for r in daily_rows:
            series_by_code.setdefault(str(r["code"]), []).append({
                "date": str(r["trade_date"]),
                "shares": float(r["shares"] or 0.0),
                "nav": float(r["nav"] or 0.0),
                "acc_nav": float(r["acc_nav"] or 0.0) if has_acc_nav else 0.0,
                "aum": float(r["aum"] or 0.0),
            })

        # 3. 逐只 ETF 计算多周期净申赎（亿元 = 每日 Δshares * nav / 1e8）
        #    注意：etf_daily.shares 单位为亿份或份？通过 aum / nav 反推校验单位，确保零单位错误！
        etf_metrics: dict[str, dict[str, Any]] = {}
        for code, pts in series_by_code.items():
            if len(pts) < 2:
                continue
            # 自动判定 shares 与 aum 单位（使用最后一个 nav/aum/shares 均有效的历史点，兼容 QDII 跨境 ETF 最新日 nav=None）
            ref_pt = next((p for p in reversed(pts) if p["shares"] > 0 and p["nav"] > 0 and p["aum"] > 0), None)
            if ref_pt is not None:
                aum_is_yuan = ref_pt["aum"] > 1e6
                aum_yi_ref = ref_pt["aum"] / 1e8 if aum_is_yuan else ref_pt["aum"]
                scale_to_yi = aum_yi_ref / (ref_pt["shares"] * ref_pt["nav"])
            else:
                max_shares = max((p["shares"] for p in pts), default=0.0)
                aum_is_yuan = False
                scale_to_yi = 1e-8 if max_shares > 1e5 else 1.0

            daily_flows_yi: list[float] = []
            for prev, curr in zip(pts, pts[1:]):
                if prev["shares"] > 0 and curr["shares"] > 0 and curr["nav"] > 0:
                    flow_yi = (curr["shares"] - prev["shares"]) * curr["nav"] * scale_to_yi
                    # 过滤拆分/合并导致的异常单日 >60% 份额跳变
                    if abs(curr["shares"] / prev["shares"] - 1.0) > 0.6:
                        flow_yi = 0.0
                    daily_flows_yi.append(flow_yi)
                else:
                    daily_flows_yi.append(0.0)

            aum_yi_series = [(p["aum"] / 1e8 if aum_is_yuan else p["aum"]) for p in pts]
            acc_series = [p["acc_nav"] for p in pts if p.get("acc_nav", 0.0) > 0]
            nav_series = acc_series if len(acc_series) >= len(pts) * 0.7 else [p["nav"] for p in pts if p["nav"] > 0]
            item: dict[str, Any] = {
                "code": code,
                "name": (meta_by_code.get(code) or {}).get("name", code),
                "category": (meta_by_code.get(code) or {}).get("category", ""),
                "sub_category": (meta_by_code.get(code) or {}).get("sub_category", ""),
                "latest_date": pts[-1]["date"],
                "aum_yi": round(aum_yi_series[-1], 2),
                "flows_yi": {},
                "flow_pct": {},
                "return_pct": {},
            }
            for w in windows:
                tail = daily_flows_yi[-w:] if len(daily_flows_yi) >= w else daily_flows_yi
                net_yi = round(sum(tail), 2)
                base_idx = max(0, len(aum_yi_series) - w - 1)
                base_aum = aum_yi_series[base_idx] or aum_yi_series[-1] or 0.0
                item["flows_yi"][f"{w}d"] = net_yi
                item["flow_pct"][f"{w}d"] = round(net_yi / base_aum * 100.0, 2) if base_aum > 0.1 else None
                item["return_pct"][f"{w}d"] = _compound_return_pct(nav_series, w)
            etf_metrics[code] = item

        # 4. 聚合大类（宽基 vs 行业主题）多周期资金流
        cat_summary: dict[str, dict[str, Any]] = {}
        for cat in ("宽基", "行业主题"):
            members = [m for m in etf_metrics.values() if m["category"] == cat]
            total_aum = round(sum(m["aum_yi"] for m in members), 2)
            cat_summary[cat] = {
                "count": len(members),
                "aum_yi": total_aum,
                "flows_yi": {f"{w}d": round(sum(m["flows_yi"].get(f"{w}d") or 0.0 for m in members), 2) for w in windows},
                "flow_pct": {
                    f"{w}d": round(sum(m["flows_yi"].get(f"{w}d") or 0.0 for m in members) / total_aum * 100.0, 2)
                    if total_aum > 1.0
                    else None
                    for w in windows
                },
            }

        # 5. 聚合 21 个行业映射组的多周期 ETF 申赎
        groups: dict[str, dict[str, Any]] = {}
        for group_name, _keywords, codes in INDUSTRY_TO_ETF_SPECS:
            members = [etf_metrics[c] for c in codes if c in etf_metrics]
            if not members:
                continue
            total_aum = round(sum(m["aum_yi"] for m in members), 2)
            flows = {f"{w}d": round(sum(m["flows_yi"].get(f"{w}d") or 0.0 for m in members), 2) for w in windows}
            flow_pct = {
                f"{w}d": round(flows[f"{w}d"] / total_aum * 100.0, 2) if total_aum > 0.5 else None
                for w in windows
            }
            groups[group_name] = {
                "group": group_name,
                "codes": [m["code"] for m in members],
                "names": [m["name"] for m in members],
                "aum_yi": total_aum,
                "flows_yi": flows,
                "flow_pct": flow_pct,
                "latest_date": max(m["latest_date"] for m in members),
            }

        return {
            "available": True,
            "as_of": latest_date or idx_as_of,
            "benchmark_hs300": hs300_ret,
            "category_summary": cat_summary,
            "groups": groups,
            "by_code": etf_metrics,
            "etf_count": len(etf_metrics),
        }
    finally:
        conn.close()


def parse_eastmoney_fflow_klines(klines: list[str]) -> list[dict[str, Any]]:
    """解析 push2his fflow/daykline/get 返回的每日资金流 + 点位 + 涨跌幅序列（最多 120 个交易日）。"""
    parsed: list[dict[str, Any]] = []
    for raw in klines or []:
        parts = str(raw).split(",")
        if len(parts) < 13:
            continue
        trade_date = parts[0].strip()[:10]
        if len(trade_date) != 10:
            continue
        try:
            main_yuan = float(parts[1])
            large_yuan = float(parts[4])
            super_yuan = float(parts[5])
            main_pct = float(parts[6])
            close = float(parts[11])
            pct_chg = float(parts[12])
        except ValueError:
            continue
        # 若主力净占比绝对值 >= 0.1%，用 main_yuan / (main_pct/100) 反推当日估算成交额（亿元），用于拥挤度分位计算
        est_amount_yi: float | None = None
        if abs(main_pct) >= 0.1 and abs(main_yuan) > 0:
            est_amt = abs(main_yuan) / (abs(main_pct) / 100.0) / 1e8
            if 0.5 <= est_amt <= 20000.0:
                est_amount_yi = round(est_amt, 2)
        parsed.append({
            "trade_date": trade_date,
            "close": round(close, 2),
            "pct_chg": round(pct_chg, 2),
            "main_net_yi": round(main_yuan / 1e8, 3),
            "super_large_net_yi": round(super_yuan / 1e8, 3),
            "large_net_yi": round(large_yuan / 1e8, 3),
            "main_net_pct": round(main_pct, 2),
            "est_amount_yi": est_amount_yi,
        })
    parsed.sort(key=lambda x: x["trade_date"])
    return parsed


def fetch_board_120d_history(board_code: str, *, timeout: float = 8.0) -> list[dict[str, Any]]:
    """拉取单个东财行业板块近 120 个交易日的每日主力资金流 + 收盘点位序列。"""
    from advisor.connectors.free_market_data import _http_get_json

    code = str(board_code or "").strip()
    if not code:
        return []
    data = _http_get_json(
        "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
        params={
            "secid": f"90.{code}",
            "lmt": "150",
            "klt": "101",
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63",
        },
        timeout=timeout,
        bypass_proxy=True,
    )
    klines = (data.get("data") or {}).get("klines") or []
    return parse_eastmoney_fflow_klines(klines)


def compute_board_multi_horizon_metrics(
    history: list[dict[str, Any]],
    *,
    hs300_returns: dict[str, float | None] | None = None,
    etf_group_info: dict[str, Any] | None = None,
    today_change_pct: float | None = None,
    today_main_net_yi: float | None = None,
) -> dict[str, Any]:
    """基于 60–120 日历史序列 + 基准沪深 300 + 行业 ETF 申赎，计算周期匹配的行业指标与 v3 综合评分。"""
    hs300 = hs300_returns or {}
    closes = [float(p["close"]) for p in history if p.get("close") and float(p["close"]) > 0]
    days = len(history)

    ret_5d = _compound_return_pct(closes, 5)
    ret_20d = _compound_return_pct(closes, 20)
    ret_60d = _compound_return_pct(closes, 60)
    ret_120d = _compound_return_pct(closes, 120)

    def _rs(ret: float | None, bench: float | None) -> float | None:
        if ret is None or bench is None:
            return None
        return round(ret - bench, 2)

    rs_20d = _rs(ret_20d, hs300.get("20d"))
    rs_60d = _rs(ret_60d, hs300.get("60d"))
    rs_120d = _rs(ret_120d, hs300.get("120d"))

    def _sum_field(field: str, w: int) -> float | None:
        if not history:
            return None
        tail = history[-w:] if len(history) >= w else history
        return round(sum(float(x.get(field) or 0.0) for x in tail), 2)

    inflow_5d = _sum_field("main_net_yi", 5)
    inflow_20d = _sum_field("main_net_yi", 20)
    inflow_60d = _sum_field("main_net_yi", 60)
    inflow_120d = _sum_field("main_net_yi", 120)
    super_60d = _sum_field("super_large_net_yi", 60)
    super_120d = _sum_field("super_large_net_yi", 120)

    tail_60 = history[-60:] if len(history) >= 60 else history
    main_pct_60d = (
        round(sum(float(x.get("main_net_pct") or 0.0) for x in tail_60) / len(tail_60), 2)
        if tail_60
        else None
    )
    inflow_pos_ratio_60d = (
        round(sum(1 for x in tail_60 if float(x.get("main_net_yi") or 0.0) > 0) / len(tail_60) * 100.0, 1)
        if tail_60
        else None
    )

    # 拥挤度：近 5 日平均估算成交额在过去 120 日中的历史分位（0–100%）
    amt_series = [float(x["est_amount_yi"]) for x in history if x.get("est_amount_yi")]
    recent_amts = [float(x["est_amount_yi"]) for x in history[-5:] if x.get("est_amount_yi")]
    recent_amt_avg = sum(recent_amts) / len(recent_amts) if recent_amts else None
    crowding_120d_pct = _percentile_rank(amt_series, recent_amt_avg) if recent_amt_avg is not None else None

    dd_from_high = _drawdown_from_high_pct(closes[-120:] if len(closes) >= 120 else closes)
    max_dd_120d = _max_drawdown_pct(closes[-120:] if len(closes) >= 120 else closes)

    # ETF 申赎联动
    etf_flows = (etf_group_info or {}).get("flows_yi") or {}
    etf_pcts = (etf_group_info or {}).get("flow_pct") or {}
    etf_20d_yi = etf_flows.get("20d")
    etf_60d_yi = etf_flows.get("60d")
    etf_120d_yi = etf_flows.get("120d")
    etf_60d_pct = etf_pcts.get("60d")
    etf_120d_pct = etf_pcts.get("120d")

    # v3 60–120 日周期匹配综合评分（满分 100，40–85 为常规分布，>85 强势配置，<40 弱势/规避）
    # 1) 中周期超额与趋势 (35%)
    r60_anchor = rs_60d if rs_60d is not None else (ret_60d or 0.0)
    r120_anchor = rs_120d if rs_120d is not None else (ret_120d or 0.0)
    trend_60_score = _clamp(50.0 + r60_anchor * 1.4, 5.0, 95.0)
    trend_120_score = _clamp(50.0 + r120_anchor * 0.9, 5.0, 95.0)
    trend_mid_score = round(trend_60_score * 0.57 + trend_120_score * 0.43, 2)

    # 2) 中周期资金持续度 (35%：ETF 60D/120D 硬申赎 + 板块 60D 主力占比与正天数)
    main_flow_score = _clamp(
        50.0 + (main_pct_60d or 0.0) * 12.0 + ((inflow_pos_ratio_60d or 50.0) - 50.0) * 0.6,
        5.0,
        95.0,
    )
    if etf_60d_pct is not None or etf_120d_pct is not None:
        etf_rate = (etf_60d_pct or 0.0) * 0.6 + (etf_120d_pct or etf_60d_pct or 0.0) * 0.4
        etf_flow_score = _clamp(50.0 + etf_rate * 2.2, 5.0, 95.0)
        capital_mid_score = round(etf_flow_score * 0.57 + main_flow_score * 0.43, 2)
    else:
        capital_mid_score = round(main_flow_score, 2)

    # 3) 20 日近端确认 (15%)
    r20_anchor = rs_20d if rs_20d is not None else (ret_20d or 0.0)
    confirm_20d_score = _clamp(
        50.0 + r20_anchor * 2.2 + (5.0 if (inflow_20d or 0.0) > 0 else -3.0),
        5.0,
        95.0,
    )

    # 4) 拥挤度与过热风控 (15%：拥挤度 35%–75% 最健康，>88% 明显扣分防止高位接盘)
    crowding_label = "适中"
    if crowding_120d_pct is None:
        crowding_score = 55.0
        crowding_label = "未知"
    elif crowding_120d_pct >= 90.0:
        crowding_score = 20.0
        crowding_label = "高拥挤预警"
    elif crowding_120d_pct >= 80.0:
        crowding_score = 40.0
        crowding_label = "偏拥挤"
    elif crowding_120d_pct >= 35.0:
        crowding_score = 80.0
        crowding_label = "配置舒适区"
    else:
        crowding_score = 62.0
        crowding_label = "低拥挤/冷门"

    overheat_penalty = 0.0
    if (ret_60d or 0.0) > 35.0 and (inflow_5d or 0.0) < 0:
        overheat_penalty += 8.0
    if crowding_120d_pct is not None and crowding_120d_pct >= 92.0 and (ret_20d or 0.0) > 15.0:
        overheat_penalty += 6.0

    horizon_score = round(
        _clamp(
            trend_mid_score * 0.35
            + capital_mid_score * 0.35
            + confirm_20d_score * 0.15
            + crowding_score * 0.15
            - overheat_penalty,
            5.0,
            95.0,
        ),
        2,
    )

    # 60–120 日配置阶段标签
    if horizon_score >= 68 and crowding_label != "高拥挤预警":
        stance = "中周期强势配置"
    elif horizon_score >= 58 and crowding_label == "高拥挤预警":
        stance = "景气但偏拥挤（忌追高）"
    elif horizon_score >= 55:
        stance = "温和蓄势/观察加仓"
    elif horizon_score <= 42:
        stance = "中周期走弱/规避"
    else:
        stance = "震荡分化/精选个股"

    return {
        "history_days": days,
        "history_as_of": history[-1]["trade_date"] if history else "",
        "return_5d": ret_5d,
        "return_20d": ret_20d,
        "return_60d": ret_60d,
        "return_120d": ret_120d,
        "rs_20d": rs_20d,
        "rs_60d": rs_60d,
        "rs_120d": rs_120d,
        "main_inflow_1d_yi": today_main_net_yi,
        "main_inflow_5d_yi": inflow_5d,
        "main_inflow_20d_yi": inflow_20d,
        "main_inflow_60d_yi": inflow_60d,
        "main_inflow_120d_yi": inflow_120d,
        "super_large_60d_yi": super_60d,
        "super_large_120d_yi": super_120d,
        "main_inflow_pct_60d": main_pct_60d,
        "inflow_pos_ratio_60d": inflow_pos_ratio_60d,
        "drawdown_120d_high_pct": dd_from_high,
        "max_drawdown_120d_pct": max_dd_120d,
        "crowding_120d_pct": crowding_120d_pct,
        "crowding_label": crowding_label,
        "etf_group": (etf_group_info or {}).get("group") or "",
        "etf_codes": (etf_group_info or {}).get("codes") or [],
        "etf_flow_20d_yi": etf_20d_yi,
        "etf_flow_60d_yi": etf_60d_yi,
        "etf_flow_120d_yi": etf_120d_yi,
        "etf_flow_60d_pct": etf_60d_pct,
        "etf_flow_120d_pct": etf_120d_pct,
        "trend_mid_score": trend_mid_score,
        "capital_mid_score": capital_mid_score,
        "confirm_20d_score": round(confirm_20d_score, 2),
        "crowding_score": crowding_score,
        "horizon_score": horizon_score,
        "horizon_stance": stance,
        "today_change_pct": today_change_pct,
    }


def enrich_industry_rows_multi_horizon(
    rows: list[dict[str, Any]],
    *,
    project_root: Path | None = None,
    db: Any = None,
    etf_db_path: Path | None = None,
    fetch_remote_history: bool = True,
    max_workers: int = 8,
    expected_latest_date: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """为 55 个行业行注入 20D/60D/120D 资金流、超额收益、拥挤度分位与 ETF 申赎联动，并持久化入 SQLite。"""
    etf_summary = compute_etf_multi_horizon_flows(etf_db_path, project_root=project_root)
    hs300_ret = etf_summary.get("benchmark_hs300") or {}
    etf_groups = etf_summary.get("groups") or {}

    # 1. 先检查本地 SQLite 历史缓存，减少外网并发请求
    cached_dates: dict[str, tuple[str, int]] = {}
    if db is not None and hasattr(db, "industry_flow_coverage"):
        try:
            cached_dates = db.industry_flow_coverage()
        except Exception:
            cached_dates = {}

    histories: dict[str, list[dict[str, Any]]] = {}
    to_fetch: dict[str, str] = {}
    for row in rows:
        code = str(row.get("board_code") or row.get("code") or "").strip()
        name = str(row.get("industry") or row.get("name") or "").strip()
        if not code or code in histories or code in to_fetch:
            continue
        last_d, cnt = cached_dates.get(code, ("", 0))
        is_fresh = cnt >= 60 and (not expected_latest_date or last_d >= expected_latest_date)
        if is_fresh and db is not None and hasattr(db, "get_industry_flow_history"):
            histories[code] = db.get_industry_flow_history(code, limit=130)
        elif fetch_remote_history:
            to_fetch[code] = name
        elif db is not None and cnt > 0 and hasattr(db, "get_industry_flow_history"):
            histories[code] = db.get_industry_flow_history(code, limit=130)

    fetched_count = 0
    failed_codes: list[str] = []
    if to_fetch:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(to_fetch)))) as pool:
            fmap = {pool.submit(fetch_board_120d_history, code): (code, name) for code, name in to_fetch.items()}
            for fut in as_completed(fmap):
                code, name = fmap[fut]
                try:
                    pts = fut.result()
                except Exception:
                    pts = []
                if pts:
                    histories[code] = pts
                    fetched_count += 1
                    if db is not None and hasattr(db, "upsert_industry_flow_daily"):
                        try:
                            db.upsert_industry_flow_daily(code, name, pts)
                        except Exception:
                            pass
                else:
                    failed_codes.append(code)
                    if db is not None and hasattr(db, "get_industry_flow_history"):
                        old = db.get_industry_flow_history(code, limit=130)
                        if old:
                            histories[code] = old

    # 2. 对每个行业计算多周期指标并更新评分
    enriched: list[dict[str, Any]] = []
    horizon_covered = 0
    for row in rows:
        item = dict(row)
        code = str(item.get("board_code") or item.get("code") or "").strip()
        name = str(item.get("industry") or item.get("name") or "").strip()
        hist = histories.get(code) or []
        spec = match_industry_etf_spec(name)
        etf_info = etf_groups.get(spec[0]) if spec else None

        if len(hist) >= 15:
            horizon_covered += 1
            last_pt = hist[-1]
            if item.get("latest_change_pct") is None and last_pt.get("pct_chg") is not None:
                chg_v = round(float(last_pt["pct_chg"]), 2)
                item["latest_change_pct"] = chg_v
                item["changes"] = [f"{chg_v:+.2f}%"]
            if item.get("net_inflow") is None and last_pt.get("main_net_yi") is not None:
                inf_v = round(float(last_pt["main_net_yi"]), 2)
                item["net_inflow"] = inf_v
                item["net_inflows"] = [f"{inf_v:+.2f}亿"]
            if not item.get("dates") and last_pt.get("trade_date"):
                item["dates"] = [str(last_pt["trade_date"])]
            metrics = compute_board_multi_horizon_metrics(
                hist,
                hs300_returns=hs300_ret,
                etf_group_info=etf_info,
                today_change_pct=item.get("latest_change_pct"),
                today_main_net_yi=item.get("net_inflow"),
            )
            item["short_term_score"] = item.get("total_score")
            item["total_score"] = metrics["horizon_score"]
            item["horizon_metrics"] = metrics
            # 展平关键字段方便前端表格、JSON 导出与大模型直接读取
            for k in (
                "return_5d",
                "return_20d",
                "return_60d",
                "return_120d",
                "rs_20d",
                "rs_60d",
                "rs_120d",
                "main_inflow_5d_yi",
                "main_inflow_20d_yi",
                "main_inflow_60d_yi",
                "main_inflow_120d_yi",
                "super_large_60d_yi",
                "main_inflow_pct_60d",
                "inflow_pos_ratio_60d",
                "crowding_120d_pct",
                "crowding_label",
                "drawdown_120d_high_pct",
                "etf_group",
                "etf_flow_20d_yi",
                "etf_flow_60d_yi",
                "etf_flow_120d_yi",
                "etf_flow_60d_pct",
                "horizon_stance",
                "history_days",
                "history_as_of",
            ):
                item[k] = metrics[k]
            item["formula_version"] = "v3_horizon_60_120d"
        else:
            # 无足够历史时保留当日评分，但若匹配到行业 ETF 仍补充 60D/120D ETF 硬资金
            if etf_info:
                item["etf_group"] = etf_info["group"]
                item["etf_flow_20d_yi"] = etf_info["flows_yi"].get("20d")
                item["etf_flow_60d_yi"] = etf_info["flows_yi"].get("60d")
                item["etf_flow_120d_yi"] = etf_info["flows_yi"].get("120d")
                item["etf_flow_60d_pct"] = etf_info["flow_pct"].get("60d")
        enriched.append(item)

    enriched.sort(key=lambda x: float(x.get("total_score") or 0.0), reverse=True)
    for idx, item in enumerate(enriched, 1):
        item["rank"] = idx

    meta = {
        "horizon_mode": "60_120d" if horizon_covered > 0 else "intraday_fallback",
        "formula_version": "v3_horizon_60_120d" if horizon_covered > 0 else "v2_free_unified",
        "formula_note": (
            "v3 60–120 日持股周期匹配评分：60/120D 相对沪深 300 超额(35%) + 行业 ETF 60/120D 净申赎与主力持续度(35%) + 20D 趋势确认(15%) + 120D 拥挤度风控(15%)；当日涨跌与资金仅作择时参考"
            if horizon_covered > 0
            else "未获取到 60–120 日历史序列，已回退为当日统一量纲评分"
        ),
        "horizon_covered_count": horizon_covered,
        "total_industries": len(enriched),
        "remote_fetched_count": fetched_count,
        "failed_count": len(failed_codes),
        "etf_multi_horizon": etf_summary,
        "computed_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
    }
    return enriched, meta
