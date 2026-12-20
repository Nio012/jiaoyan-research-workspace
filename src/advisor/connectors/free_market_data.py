"""Zero-quota multi-channel market & industry research data collector.

Provides reliable, zero-credit structured data via:
1. Eastmoney public board & batch stock snapshot APIs (push2.eastmoney.com)
2. Eastmoney public research reports API (reportapi.eastmoney.com)
3. Eastmoney public news search & 7x24 fast news APIs
4. Yahoo Finance global index / US & HK stock anchor APIs
5. Tonghuashun fuyao MCP cross-verification (when configured)

Used both as the primary zero-quota engine and as automatic fallback whenever
paid/credit-limited Eastmoney Miaoxiang endpoints return status=-1 or quota errors.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from advisor.analysis.eastmoney_rotation import IndustryObservation, load_mapping, score_observation
from advisor.web.data_freshness import SHANGHAI, latest_cn_closed_trading_day, shanghai_now

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
EASTMONEY_PUSH2_HOSTS: tuple[str, ...] = (
    "82.push2.eastmoney.com",
    "push2.eastmoney.com",
)

# Tencent qt.gtimg.cn independent fallback codes for overseas peers (0.15s, never shares push2 rate limit)
OVERSEAS_SYMBOL_TO_TENCENT: dict[str, str] = {
    "^IXIC": "usNDX",
    "^GSPC": "usINX",
    "^DJI": "usDJI",
    "^SOX": "usSOXX",
    "^HSI": "hkHSI",
    "^HSTECH": "hkHSTECH",
    "NVDA": "usNVDA",
    "COHR": "usCOHR",
    "LITE": "usLITE",
    "AVGO": "usAVGO",
    "ANET": "usANET",
    "TSM": "usTSM",
    "ASML": "usASML",
    "AMD": "usAMD",
    "MU": "usMU",
    "TSLA": "usTSLA",
    "ISRG": "usISRG",
    "ALB": "usALB",
    "LLY": "usLLY",
    "NVO": "usNVO",
    "ABBV": "usABBV",
    "MRK": "usMRK",
    "SMCI": "usSMCI",
    "VRT": "usVRT",
    "MSFT": "usMSFT",
    "ENPH": "usENPH",
    "FSLR": "usFSLR",
    "LMT": "usLMT",
    "GS": "usGS",
    "JPM": "usJPM",
    "KO": "usKO",
    "AAPL": "usAAPL",
    "GOOGL": "usGOOGL",
    "META": "usMETA",
    "QQQ": "usQQQ",
    "SOXX": "usSOXX",
}

# Core global market anchors for unified Decision Overview overseas mapping
# Format: (eastmoney_secid, display_label, group_name, yahoo_fallback_symbol)
OVERSEAS_CORE_SYMBOLS: tuple[tuple[str, str, str, str], ...] = (
    ("100.NDX", "纳斯达克指数", "美股指数", "^IXIC"),
    ("100.SPX", "标普500", "美股指数", "^GSPC"),
    ("100.DJIA", "道琼斯工业", "美股指数", "^DJI"),
    ("105.SOXX", "费城半导体ETF (SOXX)", "科技风向标", "^SOX"),
    ("105.QQQ", "纳指100ETF (QQQ)", "美股科技", "QQQ"),
    ("100.HSI", "恒生指数", "港股基准", "^HSI"),
    ("124.HSTECH", "恒生科技", "港股科技", "^HSTECH"),
    ("100.N225", "日经225", "亚太基准", "^N225"),
    ("105.NVDA", "英伟达 (NVDA)", "AI算力龙头", "NVDA"),
    ("105.AAPL", "苹果 (AAPL)", "消费电子", "AAPL"),
    ("105.MSFT", "微软 (MSFT)", "海外云厂", "MSFT"),
    ("105.GOOGL", "谷歌 (GOOGL)", "海外云厂", "GOOGL"),
    ("105.META", "Meta (META)", "海外云厂", "META"),
    ("105.TSLA", "特斯拉 (TSLA)", "新能源/智驾", "TSLA"),
    ("106.TSM", "台积电 (TSM)", "全球代工", "TSM"),
    ("105.AVGO", "博通 (AVGO)", "AI芯片/光通信", "AVGO"),
    ("101.GC00Y", "COMEX黄金", "大宗避险", "GC=F"),
    ("102.CL00Y", "WTI原油", "能源通胀", "CL=F"),
    ("100.UDI", "美元指数 (DXY)", "全球流动性", "DX-Y.NYB"),
)

# Eastmoney secid map for overseas industry peers (zero-quota direct domestic endpoint)
OVERSEAS_SYMBOL_TO_EM_SECID: dict[str, str] = {
    "^IXIC": "100.NDX",
    "^GSPC": "100.SPX",
    "^DJI": "100.DJIA",
    "^SOX": "105.SOXX",
    "^HSI": "100.HSI",
    "^HSTECH": "124.HSTECH",
    "^N225": "100.N225",
    "NVDA": "105.NVDA",
    "COHR": "106.COHR",
    "LITE": "105.LITE",
    "AVGO": "105.AVGO",
    "ANET": "106.ANET",
    "TSM": "106.TSM",
    "ASML": "105.ASML",
    "AMD": "105.AMD",
    "MU": "105.MU",
    "TSLA": "105.TSLA",
    "ISRG": "105.ISRG",
    "ALB": "106.ALB",
    "LLY": "106.LLY",
    "NVO": "106.NVO",
    "ABBV": "106.ABBV",
    "MRK": "106.MRK",
    "SMCI": "105.SMCI",
    "VRT": "106.VRT",
    "MSFT": "105.MSFT",
    "ENPH": "105.ENPH",
    "FSLR": "105.FSLR",
    "LMT": "106.LMT",
    "GS": "106.GS",
    "JPM": "106.JPM",
    "KO": "106.KO",
    "AAPL": "105.AAPL",
    "GOOGL": "105.GOOGL",
    "META": "105.META",
    "QQQ": "105.QQQ",
    "SOXX": "105.SOXX",
}

# Curated high-frequency industry chain anchors (A-share leaders + board aliases + global peers)
CHAIN_KNOWLEDGE_ANCHORS: tuple[dict[str, Any], ...] = (
    {
        "keywords": ("光模块", "CPO", "光通信", "共封装", "高速光", "光引擎", "LPO"),
        "board_aliases": ("CPO概念", "共封装光学", "光通信模块", "光模块", "通信设备"),
        "a_shares": ("300308", "300502", "300394", "000988", "002281", "603083", "301205", "688498", "688205", "300570"),
        "overseas": (("NVDA", "英伟达"), ("COHR", "Coherent"), ("LITE", "Lumentum"), ("AVGO", "博通"), ("ANET", "Arista"), ("^SOX", "费城半导体")),
    },
    {
        "keywords": ("半导体", "芯片", "集成电路", "晶圆", "光刻", "存储", "GPU", "算力芯片"),
        "board_aliases": ("半导体", "芯片概念", "存储芯片", "半导体概念"),
        "a_shares": ("688981", "002371", "688041", "688256", "688012", "603501", "603986", "688008", "002049", "688072"),
        "overseas": (("^SOX", "费城半导体"), ("NVDA", "英伟达"), ("TSM", "台积电"), ("ASML", "阿斯麦"), ("AMD", "AMD"), ("MU", "美光")),
    },
    {
        "keywords": ("人形机器人", "机器人", "减速器", "丝杠", "灵巧手", "执行器"),
        "board_aliases": ("人形机器人", "机器人执行器", "减速器", "电机"),
        "a_shares": ("002050", "601689", "300124", "688017", "603728", "002472", "603667", "300024", "002747", "601100"),
        "overseas": (("TSLA", "特斯拉"), ("NVDA", "英伟达"), ("ISRG", "直觉外科"), ("FANUY", "发那科")),
    },
    {
        "keywords": ("固态电池", "锂电", "电池", "储能", "新能源车", "动力电池"),
        "board_aliases": ("固态电池", "电池", "锂电池", "能源金属"),
        "a_shares": ("300750", "002594", "300014", "002074", "002709", "603659", "300450", "002812", "688063", "300274"),
        "overseas": (("TSLA", "特斯拉"), ("QS", "QuantumScape"), ("ALB", "雅保"), ("LIT", "全球锂电ETF")),
    },
    {
        "keywords": ("创新药", "医药", "生物制药", "CXO", "ADC", "GLP-1", "18A"),
        "board_aliases": ("创新药", "生物制品", "化学制药", "医疗服务"),
        "a_shares": ("600276", "688235", "603259", "300760", "688506", "002422", "688180", "300347", "600196", "000661"),
        "overseas": (("XBI", "标普生物科技ETF"), ("LLY", "礼来"), ("NVO", "诺和诺德"), ("ABBV", "艾伯维"), ("MRK", "默沙东")),
    },
    {
        "keywords": ("AI", "人工智能", "算力", "服务器", "液冷", "PCB", "数据中心", "IDC"),
        "board_aliases": ("算力概念", "液冷概念", "AI芯片", "东数西算", "印制电路板"),
        "a_shares": ("601138", "000977", "603019", "002463", "300476", "002837", "300308", "688041", "002384", "300442"),
        "overseas": (("NVDA", "英伟达"), ("SMCI", "超微电脑"), ("VRT", "维谛技术"), ("AVGO", "博通"), ("MSFT", "微软"), ("^IXIC", "纳斯达克")),
    },
    {
        "keywords": ("薄膜电容", "被动元件", "MLCC", "电容", "电子元件"),
        "board_aliases": ("电子元件", "被动元件", "被动器件"),
        "a_shares": ("600563", "300408", "000636", "002138", "002484", "603267", "300726", "002273"),
        "overseas": (("TDK", "TDK"), ("^SOX", "费城半导体"), ("TSLA", "特斯拉")),
    },
    {
        "keywords": ("光伏", "逆变器", "组件", "硅料", "风电"),
        "board_aliases": ("光伏设备", "风电设备", "电网设备"),
        "a_shares": ("300274", "601012", "600438", "688223", "002459", "688599", "605117", "300763"),
        "overseas": (("TAN", "太阳能ETF"), ("ENPH", "Enphase"), ("FSLR", "First Solar")),
    },
    {
        "keywords": ("军工", "航空", "航天", "商业航天", "低空经济", "导弹"),
        "board_aliases": ("航天航空", "船舶制造", "商业航天", "低空经济"),
        "a_shares": ("600893", "600760", "000768", "600150", "002179", "600038", "688281", "002025"),
        "overseas": (("LMT", "洛克希德马丁"), ("RTX", "雷神"), ("NOC", "诺斯罗普"), ("ITA", "美国航空航天ETF")),
    },
    {
        "keywords": ("券商", "证券", "非银", "金融", "银行", "保险"),
        "board_aliases": ("证券", "银行", "保险", "多元金融"),
        "a_shares": ("600030", "300059", "601688", "601211", "600036", "601318", "601398", "601601"),
        "overseas": (("XLF", "美国金融ETF"), ("GS", "高盛"), ("JPM", "摩根大通")),
    },
    {
        "keywords": ("白酒", "消费", "食品饮料", "家电"),
        "board_aliases": ("酿酒行业", "食品饮料", "家电行业"),
        "a_shares": ("600519", "000858", "000568", "600809", "002304", "000333", "600690", "600887"),
        "overseas": (("XLP", "必选消费ETF"), ("KO", "可口可乐"), ("DEO", "帝亚吉欧")),
    },
)

# Common alias map from eastmoney_industry_mapping.yaml proxy names to live Eastmoney board names
INDUSTRY_NAME_ALIASES: dict[str, tuple[str, ...]] = {
    "IT服务": ("软件开发", "互联网服务", "计算机设备"),
    "光学光电子": ("光学光电子", "消费电子"),
    "电子化学品": ("电子化学品", "化学制品"),
    "风电设备": ("风电设备",),
    "光伏设备": ("光伏设备",),
    "电网设备": ("电网设备",),
    "通用设备": ("通用设备",),
    "专用设备": ("专用设备",),
    "自动化设备": ("自动化设备", "仪器仪表"),
    "工业金属": ("有色金属", "小金属"),
    "贵金属": ("贵金属",),
    "能源金属": ("能源金属",),
    "小金属": ("小金属",),
    "煤炭开采": ("煤炭行业", "煤炭开采"),
    "油服工程": ("采掘行业", "石油行业"),
    "炼化及贸易": ("石油行业", "化学原料"),
    "基础化工": ("化学制品", "化学原料", "化工行业"),
    "农化制品": ("农化制品", "化肥行业", "农药兽药"),
    "化学纤维": ("化纤行业",),
    "白酒": ("酿酒行业",),
    "饮料乳品": ("食品饮料",),
    "休闲食品": ("食品饮料",),
    "白色家电": ("家电行业",),
    "黑色家电": ("家电行业",),
    "小家电": ("家电行业",),
    "医疗器械": ("医疗器械",),
    "医疗服务": ("医疗服务",),
    "化学制药": ("化学制药",),
    "生物制品": ("生物制品",),
    "中药": ("中药",),
    "证券": ("证券",),
    "保险": ("保险",),
    "国有大型银行": ("银行",),
    "股份制银行": ("银行",),
    "城商行": ("银行",),
    "航空装备": ("航天航空",),
    "航天装备": ("航天航空",),
    "航海装备": ("船舶制造",),
    "军工电子": ("航天航空", "电子元件"),
    "乘用车": ("汽车整车",),
    "汽车零部件": ("汽车零部件",),
    "房地产开发": ("房地产开发",),
    "建筑装饰": ("工程建设", "装修装饰"),
    "建材": ("水泥建材", "装修建材"),
    "水泥": ("水泥建材",),
    "钢铁": ("钢铁行业",),
    "电力": ("电力行业",),
    "航运港口": ("航运港口",),
    "物流": ("物流行业",),
    "航空机场": ("航空机场",),
    "传媒": ("文化传媒",),
    "游戏": ("游戏",),
    "影视院线": ("文化传媒",),
    "养殖业": ("农牧饲渔",),
    "种植业": ("农牧饲渔",),
}


def is_valid_eastmoney_api_response(resp: Any) -> bool:
    """Detect quota-exhausted / failed Eastmoney Miaoxiang responses (status=-1 / data=null)."""
    if not isinstance(resp, dict) or not resp:
        return False
    status = resp.get("status")
    if isinstance(status, (int, float)) and status < 0:
        return False
    if str(status or "").strip() == "-1":
        return False
    msg = str(resp.get("message") or resp.get("msg") or "")
    if any(k in msg for k in ("积分", "用完", "配额", "过期", "无效", "unauthorized", "quota")):
        return False
    if "data" in resp and resp["data"] is None:
        return False
    return True


def _http_get_text(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 6.0,
    bypass_proxy: bool = True,
    retries: int = 1,
) -> str | None:
    urls_to_try: list[str] = [url]
    if "://push2.eastmoney.com/" in url:
        urls_to_try = [url.replace("://push2.eastmoney.com/", f"://{host}/", 1) for host in EASTMONEY_PUSH2_HOSTS]
    curl_bin = shutil.which("curl")
    headers = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}
    attempts = max(retries, len(urls_to_try))
    for idx in range(attempts):
        base_url = urls_to_try[idx % len(urls_to_try)]
        full_url = base_url
        if params:
            sep = "&" if "?" in base_url else "?"
            full_url = f"{base_url}{sep}{urllib.parse.urlencode(params)}"
        if curl_bin:
            cmd = [
                curl_bin, "-fsS", "--http1.1",
                "--max-time", str(int(max(3, timeout))),
                "-A", UA,
                "-H", "Referer: https://quote.eastmoney.com/",
            ]
            if bypass_proxy:
                cmd.extend(["--noproxy", "*"])
            cmd.append(full_url)
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2, check=False)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout
            except Exception:
                pass
        else:
            try:
                sess = requests.Session()
                if bypass_proxy:
                    sess.trust_env = False
                resp = sess.get(full_url, headers=headers, timeout=timeout)
                if resp.status_code == 200 and resp.text.strip():
                    return resp.text
            except Exception:
                pass
        if idx + 1 < attempts:
            time.sleep(0.15)
    return None


def _http_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 8.0,
    bypass_proxy: bool = True,
) -> dict[str, Any]:
    text = _http_get_text(url, params=params, timeout=timeout, bypass_proxy=bypass_proxy)
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _to_float(val: Any) -> float | None:
    if val in (None, "", "-", "--"):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _secid(code: str) -> str:
    digits = re.search(r"(\d{6})", str(code or ""))
    if not digits:
        return ""
    c = digits.group(1)
    market = "1" if c.startswith(("6", "5", "9")) else "0"
    return f"{market}.{c}"


def _thscode(code: str) -> str:
    digits = re.search(r"(\d{6})", str(code or ""))
    if not digits:
        return ""
    c = digits.group(1)
    if c.startswith(("6", "5", "9")):
        return f"{c}.SH"
    if c.startswith(("4", "8")):
        return f"{c}.BJ"
    return f"{c}.SZ"


def fetch_eastmoney_all_boards(
    board_type: str = "industry",
    max_pages: int = 6,
    sort_field: str = "f6",
) -> list[dict[str, Any]]:
    """Fetch full Eastmoney industry (t:2) or concept (t:3) board snapshot with zero API credits."""
    fs = "m:90+t:2+f:!50" if board_type == "industry" else "m:90+t:3+f:!50"
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        data = _http_get_json(
            "https://push2.eastmoney.com/api/qt/clist/get",
            params={
                "pn": page,
                "pz": 100,
                "po": 1,
                "np": 1,
                "fltt": 2,
                "invt": 2,
                "fid": sort_field,
                "fs": fs,
                "fields": "f2,f3,f4,f6,f8,f12,f14,f20,f62,f104,f105,f128,f140",
            },
            timeout=8.0,
            bypass_proxy=True,
        )
        diff = ((data.get("data") or {}).get("diff")) or []
        if not diff:
            break
        for row in diff:
            bk = str(row.get("f12") or "")
            if not bk or bk in seen:
                continue
            seen.add(bk)
            rows.append({
                "code": bk,
                "name": str(row.get("f14") or "").strip(),
                "price": _to_float(row.get("f2")),
                "change_pct": _to_float(row.get("f3")),
                "amount_yi": round((_to_float(row.get("f6")) or 0.0) / 1e8, 2) if _to_float(row.get("f6")) is not None else None,
                "turnover_pct": _to_float(row.get("f8")),
                "main_net_inflow_yi": round((_to_float(row.get("f62")) or 0.0) / 1e8, 2) if _to_float(row.get("f62")) is not None else None,
                "up_count": int(row.get("f104") or 0) if str(row.get("f104") or "").isdigit() else None,
                "down_count": int(row.get("f105") or 0) if str(row.get("f105") or "").isdigit() else None,
                "leader_name": str(row.get("f128") or "").strip(),
                "leader_code": str(row.get("f140") or "").strip(),
            })
        total = int((data.get("data") or {}).get("total") or 0)
        if total and len(rows) >= total:
            break
    return rows


def fetch_free_a_share_indexes(*, now: datetime | str | None = None) -> dict[str, Any]:
    """Fetch 6 core A-share indexes via zero-quota Eastmoney push2 (+ Tencent hot-fallback)."""
    current = shanghai_now(now)
    targets = (
        ("上证指数", "000001", "1.000001", "sh000001"),
        ("沪深300", "000300", "1.000300", "sh000300"),
        ("中证500", "000905", "1.000905", "sh000905"),
        ("中证1000", "000852", "1.000852", "sh000852"),
        ("创业板指", "399006", "0.399006", "sz399006"),
        ("科创50", "000688", "1.000688", "sh000688"),
    )
    fallback_date = latest_cn_closed_trading_day(current).isoformat()
    data = _http_get_json(
        "https://push2.eastmoney.com/api/qt/ulist.np/get",
        params={
            "fltt": 2,
            "invt": 2,
            "fields": "f12,f13,f14,f2,f3,f4,f6,f124",
            "secids": ",".join(t[2] for t in targets),
        },
        timeout=5.0,
        bypass_proxy=True,
    )
    by_code: dict[str, dict[str, Any]] = {}
    for r in ((data.get("data") or {}).get("diff")) or []:
        c = str(r.get("f12") or "")
        if not c:
            continue
        ts = r.get("f124")
        td = datetime.fromtimestamp(float(ts), tz=SHANGHAI).strftime("%Y-%m-%d") if isinstance(ts, (int, float)) and ts > 1e9 else fallback_date
        by_code[c] = {
            "close": _to_float(r.get("f2")),
            "pct_change": _to_float(r.get("f3")),
            "change": _to_float(r.get("f4")),
            "amount": _to_float(r.get("f6")),
            "trade_date": td,
            "source": "东方财富免费指数直连（零积分）",
        }
    if not by_code:
        parsed = _tencent_quote_raw([t[3] for t in targets])
        for _name, code, _sec, qk in targets:
            parts = parsed.get(qk)
            if parts and len(parts) > 37:
                dt_raw = str(parts[30] or "")[:8]
                td = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 and dt_raw.isdigit() else fallback_date
                amt_wan = _to_float(parts[37])
                by_code[code] = {
                    "close": _to_float(parts[3]),
                    "pct_change": _to_float(parts[32]),
                    "change": _to_float(parts[31]),
                    "amount": amt_wan * 10000.0 if amt_wan is not None else None,
                    "trade_date": td,
                    "source": "腾讯免费指数直连（零积分热备）",
                }
    indexes: list[dict[str, Any]] = []
    for name, code, _sec, _qk in targets:
        row = by_code.get(code)
        if row and row.get("close") is not None:
            indexes.append({"name": name, "code": code, **row})
    dates = [it["trade_date"] for it in indexes if it.get("trade_date")]
    return {
        "date": current.date().isoformat(),
        "data_as_of": max(dates) if dates else fallback_date,
        "coverage": round(len(indexes) / len(targets), 4),
        "indexes": indexes,
        "missing": [name for name, code, _, _ in targets if code not in by_code],
        "generated_at": current.isoformat(timespec="seconds"),
        "source": indexes[0]["source"] if indexes else "零积分指数通道",
        "fresh_batch_count": 1 if indexes else 0,
        "total_batches": 1,
    }


def fetch_free_55_industry_rotation(
    project_root: Path,
    *,
    now: datetime | str | None = None,
    db: Any = None,
    enrich_horizon: bool = True,
) -> dict[str, Any]:
    """Build full 55-industry rotation ranking with 60–120D multi-horizon scoring (fallback to unified v2)."""
    current = shanghai_now(now)
    mapping_path = Path(project_root) / "config" / "eastmoney_industry_mapping.yaml"
    mapping = load_mapping(mapping_path) if mapping_path.exists() else {}
    boards = fetch_eastmoney_all_boards("industry", max_pages=6)
    as_of_date = latest_cn_closed_trading_day(current).isoformat()
    if not boards:
        # push2 clist 偶发限流时，自动通过静态/缓存 55 行业 BK 代码目录直连 push2his 120 日历史接口兜底
        if not enrich_horizon or os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock":
            return {}
        bk_catalog: dict[str, dict[str, str]] = {}
        catalog_path = Path(project_root) / "config" / "eastmoney_industry_board_codes.json"
        if catalog_path.is_file():
            try:
                raw_cat = json.loads(catalog_path.read_text(encoding="utf-8"))
                if isinstance(raw_cat, dict):
                    bk_catalog = raw_cat
            except (OSError, json.JSONDecodeError):
                bk_catalog = {}
        if not bk_catalog:
            proc_dir = Path(project_root) / "data_cache" / "processed"
            for old_f in sorted(proc_dir.glob("eastmoney_industry_rotation_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    old_d = json.loads(old_f.read_text(encoding="utf-8"))
                    for r in old_d.get("ranking") or []:
                        if r.get("industry") and r.get("board_code"):
                            bk_catalog[str(r["industry"])] = {
                                "proxy_industry": str(r.get("proxy_industry") or r["industry"]),
                                "board_code": str(r["board_code"]),
                            }
                    if bk_catalog:
                        break
                except (OSError, json.JSONDecodeError):
                    continue
        if not bk_catalog:
            return {}
        seed_rows = [
            {
                "industry": ind,
                "proxy_industry": info.get("proxy_industry") or ind,
                "board_code": info["board_code"],
                "is_proxy": ind != (info.get("proxy_industry") or ind),
                "total_score": 50.0,
                "formula_version": "v3_horizon_60_120d",
                "conclusion": "待评分",
                "dates": [],
                "changes": [],
                "latest_change_pct": None,
                "net_inflows": [],
                "net_inflow": None,
            }
            for ind, info in bk_catalog.items()
            if info.get("board_code")
        ]
        from advisor.analysis.horizon_industry_flow import enrich_industry_rows_multi_horizon

        enriched_rows, horizon_meta = enrich_industry_rows_multi_horizon(
            seed_rows,
            project_root=project_root,
            db=db,
            fetch_remote_history=True,
            expected_latest_date=as_of_date,
        )
        if not enriched_rows or horizon_meta.get("horizon_covered_count", 0) == 0:
            return {}
        hist_dates = [str(r.get("history_as_of") or "") for r in enriched_rows if r.get("history_as_of")]
        resolved_as_of = max(hist_dates) if hist_dates else as_of_date
        return {
            "date": current.date().isoformat(),
            "data_as_of": resolved_as_of,
            "formula_version": str(horizon_meta.get("formula_version") or "v3_horizon_60_120d"),
            "benchmark_return": 0.0,
            "coverage": round(horizon_meta["horizon_covered_count"] / max(1, len(enriched_rows)), 4),
            "ranking": enriched_rows,
            "missing": [],
            "requested": len(enriched_rows),
            "generated_at": current.isoformat(timespec="seconds"),
            "source": f"东方财富push2his 120日历史资金流 + 行业ETF 60/120日申赎（直连周期公式 v3_horizon_60_120d · 覆盖 {horizon_meta['horizon_covered_count']}/{len(enriched_rows)} 行业）",
            "horizon_meta": horizon_meta,
            "fresh_batch_count": 11,
            "total_batches": 11,
        }

    by_name = {b["name"]: b for b in boards}
    # Determine latest trading date from SH index live quote timestamp (fallback to latest closed CN trading day)
    idx_data = _http_get_json(
        "https://push2.eastmoney.com/api/qt/ulist.np/get",
        params={"fltt": 2, "invt": 2, "fields": "f12,f124", "secids": "1.000001"},
        timeout=5.0,
        bypass_proxy=True,
    )
    diff_idx = ((idx_data.get("data") or {}).get("diff")) or []
    if diff_idx and isinstance(diff_idx[0].get("f124"), (int, float)) and diff_idx[0]["f124"] > 1e9:
        as_of_date = datetime.fromtimestamp(float(diff_idx[0]["f124"]), tz=SHANGHAI).strftime("%Y-%m-%d")

    def _match_board(industry: str, proxy: str) -> dict[str, Any] | None:
        candidates = [proxy, industry, *INDUSTRY_NAME_ALIASES.get(proxy, ()), *INDUSTRY_NAME_ALIASES.get(industry, ())]
        # 1. Exact match only first
        for cand in candidates:
            if cand in by_name:
                return by_name[cand]
        # 2. Controlled forward prefix/substring match (disallow short reverse substring mismatch)
        for cand in candidates:
            clean = cand.replace("行业", "").strip()
            if len(clean) < 2:
                continue
            for bname, brow in by_name.items():
                bclean = bname.replace("行业", "").strip()
                if bclean == clean or (len(clean) >= 3 and clean in bclean) or (len(bclean) >= 3 and bclean == clean[:len(bclean)]):
                    return brow
        return None

    # Use median board return as contemporaneous market benchmark for unified relative_strength_score
    all_chgs = sorted(float(b["change_pct"]) for b in boards if b.get("change_pct") is not None)
    benchmark_return = all_chgs[len(all_chgs) // 2] if all_chgs else 0.0

    rows: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    target_pairs = list(mapping.items()) if mapping else [(b["name"], b["name"]) for b in boards[:55]]

    for industry, proxy in target_pairs:
        b = _match_board(industry, proxy)
        if not b:
            missing.append({"industry": industry, "proxy_industry": proxy})
            continue
        chg = float(b.get("change_pct") or 0.0)
        amt = float(b.get("amount_yi") or 0.0)
        inflow = float(b.get("main_net_inflow_yi") or 0.0)
        up_n = b.get("up_count") or 0
        dn_n = b.get("down_count") or 0
        breadth = (up_n / max(1, up_n + dn_n)) * 100.0 if (up_n + dn_n) > 0 else 50.0

        obs = IndustryObservation(
            source_industry=b["name"],
            dates=[as_of_date],
            daily_returns=[chg],
            amounts_billion=[amt],
            moneyflows_billion=[inflow],
        )
        scored = score_observation(obs, benchmark_return=benchmark_return)
        total_score = float(scored["total_score"])
        conclusion = (
            "超配观察" if total_score >= 70
            else "重点观察" if total_score >= 58
            else "中性" if total_score >= 45
            else "低配/风险"
        )
        rows.append({
            **scored,
            "industry": industry,
            "proxy_industry": b["name"],
            "board_code": b["code"],
            "is_proxy": industry != b["name"],
            "total_score": total_score,
            "formula_version": "rotation_v2_unified",
            "conclusion": conclusion,
            "dates": [as_of_date],
            "changes": [f"{chg:+.2f}%"],
            "latest_change_pct": round(chg, 2),
            "amount_yi": b.get("amount_yi"),
            "net_inflows": [f"{inflow:+.2f}亿"],
            "net_inflow": inflow,
            "breadth_pct": round(breadth, 1),
            "leader_name": b.get("leader_name") or "",
            "source": "东方财富免费行业板块实时接口（统一公式 rotation_v2_unified）",
        })

    rows.sort(key=lambda r: (float(r["total_score"]), float(r.get("latest_change_pct") or 0.0)), reverse=True)
    for rank, row in enumerate(rows, 1):
        row["rank"] = rank

    formula_version = "rotation_v2_unified"
    source_label = "东方财富免费行业板块实时接口（零积分 · 统一公式 rotation_v2_unified）"
    horizon_meta: dict[str, Any] = {}
    if enrich_horizon and rows and os.environ.get("ADVISOR_DATA_MODE", "").lower() != "mock":
        try:
            from advisor.analysis.horizon_industry_flow import enrich_industry_rows_multi_horizon

            enriched_rows, horizon_meta = enrich_industry_rows_multi_horizon(
                rows,
                project_root=project_root,
                db=db,
                fetch_remote_history=True,
                expected_latest_date=as_of_date,
            )
            if enriched_rows and horizon_meta.get("horizon_covered_count", 0) > 0:
                rows = enriched_rows
                formula_version = str(horizon_meta.get("formula_version") or "v3_horizon_60_120d")
                source_label = (
                    f"东方财富行业120日历史资金流 + 行业ETF 60/120日申赎"
                    f"（周期匹配公式 {formula_version} · 覆盖 {horizon_meta['horizon_covered_count']}/{len(rows)} 行业）"
                )
        except Exception:
            pass

    return {
        "date": current.date().isoformat(),
        "data_as_of": as_of_date,
        "formula_version": formula_version,
        "benchmark_return": round(benchmark_return, 4),
        "coverage": round(len(rows) / max(1, len(target_pairs)), 4),
        "ranking": rows,
        "missing": missing,
        "requested": len(target_pairs),
        "generated_at": current.isoformat(timespec="seconds"),
        "source": source_label,
        "horizon_meta": horizon_meta,
        "fresh_batch_count": 11 if rows else 0,
        "total_batches": 11,
    }


def _fetch_yahoo_symbol(sym: str, label: str, group: str = "") -> dict[str, Any] | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym, safe='')}"
    payload = _http_get_json(url, params={"range": "1mo", "interval": "1d"}, timeout=7.0, bypass_proxy=False)
    if not payload:
        payload = _http_get_json(url, params={"range": "1mo", "interval": "1d"}, timeout=7.0, bypass_proxy=True)
    results = ((payload.get("chart") or {}).get("result")) or []
    if not results:
        return None
    r0 = results[0]
    meta = r0.get("meta") or {}
    timestamps = r0.get("timestamp") or []
    closes_raw = (((r0.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
    points = [(ts, float(c)) for ts, c in zip(timestamps, closes_raw) if c is not None]
    if not points:
        return None
    last_ts, last_close = points[-1]
    prev_close = points[-2][1] if len(points) > 1 else _to_float(meta.get("chartPreviousClose"))
    chg_1d = round((last_close / prev_close - 1.0) * 100.0, 2) if (prev_close and prev_close > 0) else None
    base_20 = points[0][1] if len(points) >= 5 else None
    chg_20d = round((last_close / base_20 - 1.0) * 100.0, 2) if (base_20 and base_20 > 0) else None
    dt_str = datetime.fromtimestamp(last_ts, tz=SHANGHAI).strftime("%Y-%m-%d")
    return {
        "entity": label,
        "symbol": sym,
        "group": group,
        "dates": [dt_str],
        "closes": [f"{last_close:.2f}"],
        "changes": [f"{chg_1d:+.2f}%" if chg_1d is not None else "--"],
        "change_1d_pct": chg_1d,
        "change_20d_pct": chg_20d,
        "currency": meta.get("currency") or "USD",
        "source": "Yahoo Finance（零积分）",
    }


def fetch_eastmoney_global_quotes(
    targets: list[tuple[str, str, str]],
) -> list[dict[str, Any]]:
    """Batch-fetch US/HK/global indices, mega-caps & commodities via direct Eastmoney push2 (sub-second, zero quota).

    targets: list of (em_secid, display_label, group_name)
    """
    if not targets:
        return []
    secid_meta = {secid: (label, group) for secid, label, group in targets if secid}
    if not secid_meta:
        return []
    data = _http_get_json(
        "https://push2.eastmoney.com/api/qt/ulist.np/get",
        params={
            "fltt": 2,
            "invt": 2,
            "fields": "f12,f13,f14,f2,f3,f4,f18,f124",
            "secids": ",".join(secid_meta.keys()),
        },
        timeout=8.0,
        bypass_proxy=True,
    )
    rows_by_secid: dict[str, dict[str, Any]] = {}
    for r in ((data.get("data") or {}).get("diff")) or []:
        m = r.get("f13")
        c = r.get("f12")
        if m is None or not c:
            continue
        secid = f"{m}.{c}"
        close = _to_float(r.get("f2"))
        chg = _to_float(r.get("f3"))
        ts = r.get("f124")
        dt_str = (
            datetime.fromtimestamp(float(ts), tz=SHANGHAI).strftime("%Y-%m-%d")
            if isinstance(ts, (int, float)) and ts > 1e9
            else shanghai_now().date().isoformat()
        )
        if close is None:
            continue
        label, group = secid_meta.get(secid, (str(r.get("f14") or c), ""))
        rows_by_secid[secid] = {
            "entity": label,
            "symbol": str(c),
            "secid": secid,
            "group": group,
            "dates": [dt_str],
            "closes": [f"{close:.2f}"],
            "changes": [f"{chg:+.2f}%" if chg is not None else "--"],
            "change_1d_pct": round(chg, 2) if chg is not None else None,
            "change_20d_pct": None,
            "source": "东方财富全球行情直连（零积分）",
        }
    return [rows_by_secid[secid] for secid, _, _ in targets if secid in rows_by_secid]


def fetch_free_overseas_mapping(*, now: datetime | str | None = None) -> dict[str, Any]:
    """Fetch 19 core global indices, mega-cap tech & commodity anchors via direct Eastmoney push2 (+ Tencent hot-fallback)."""
    current = shanghai_now(now)
    em_targets = [(secid, label, group) for secid, label, group, _ in OVERSEAS_CORE_SYMBOLS]
    items = fetch_eastmoney_global_quotes(em_targets)
    src = "东方财富全球行情直连（零积分）"
    if not items:
        t_targets = [(yf_sym, label, group) for _, label, group, yf_sym in OVERSEAS_CORE_SYMBOLS]
        items = fetch_tencent_global_quotes(t_targets)
        src = "腾讯全球行情直连（零积分热备）"
    dates = [it["dates"][0] for it in items if it.get("dates")]
    return {
        "date": current.date().isoformat(),
        "data_as_of": max(dates) if dates else current.date().isoformat(),
        "requested": len(OVERSEAS_CORE_SYMBOLS),
        "returned": len(items),
        "coverage": round(len(items) / len(OVERSEAS_CORE_SYMBOLS), 4),
        "items": items,
        "generated_at": current.isoformat(timespec="seconds"),
        "source": src,
        "fresh_batch_count": 6 if items else 0,
        "total_batches": 6,
    }


def fetch_free_eastmoney_news(keywords: list[str], *, limit_per_kw: int = 8, max_total: int = 18) -> list[dict[str, Any]]:
    """Search latest financial/industry/geopolitical news via Eastmoney public search API (zero credits)."""
    articles: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _query_one(kw: str) -> list[dict[str, Any]]:
        raw = _http_get_text(
            "https://search-api-web.eastmoney.com/search/jsonp",
            params={
                "cb": "j",
                "param": json.dumps({
                    "uid": "",
                    "keyword": kw,
                    "type": ["cmsArticleWebOld"],
                    "client": "web",
                    "clientType": "web",
                    "clientVersion": "curr",
                    "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "time", "pageIndex": 1, "pageSize": limit_per_kw, "preTag": "", "postTag": ""}},
                }, ensure_ascii=False),
            },
            timeout=7.0,
            bypass_proxy=True,
        )
        if not raw or "(" not in raw:
            return []
        try:
            obj = json.loads(raw[raw.find("(") + 1 : raw.rfind(")")])
            return (obj.get("result") or {}).get("cmsArticleWebOld") or []
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(keywords)))) as pool:
        batches = list(pool.map(_query_one, keywords))

    for rows in batches:
        for art in rows:
            title = re.sub(r"<[^>]+>", "", str(art.get("title") or "")).strip()
            if not title or title[:35] in seen:
                continue
            seen.add(title[:35])
            content = re.sub(r"<[^>]+>", "", str(art.get("content") or "")).strip()
            articles.append({
                "title": title[:140],
                "published_at": str(art.get("date") or "")[:16],
                "source": str(art.get("mediaName") or "东方财富资讯"),
                "summary": content[:260],
                "url": str(art.get("url") or ""),
            })
    articles.sort(key=lambda x: x.get("published_at") or "", reverse=True)
    return articles[:max_total]


def fetch_free_geopolitical_news(*, now: datetime | str | None = None) -> dict[str, Any]:
    """Fetch live international politics, tariff, Fed, energy & macro news (Tier 0, zero credits)."""
    current = shanghai_now(now)
    items = fetch_free_eastmoney_news(
        [
            "美联储 利率 关税 制裁 出口管制",
            "中东 俄乌 原油 航运 地缘政治",
            "央行 证监会 财政 稳增长 政策",
        ],
        limit_per_kw=6,
        max_total=15,
    )
    return {
        "date": current.date().isoformat(),
        "generated_at": current.isoformat(timespec="seconds"),
        "source": "东方财富免费财经/国际要闻检索（实时零积分）",
        "events": items,
        "items": items,
        "fresh_batch_count": 1 if items else 0,
        "total_batches": 1,
    }


def _tencent_quote_raw(q_codes: list[str], timeout: float = 5.0) -> dict[str, list[str]]:
    """Fetch batch quotes from Tencent qt.gtimg.cn (independent zero-quota fallback, sub-second)."""
    cleaned = [c for c in dict.fromkeys(q_codes) if c]
    if not cleaned:
        return {}
    url = f"https://qt.gtimg.cn/q={','.join(cleaned)}"
    curl_bin = shutil.which("curl")
    raw_bytes = b""
    if curl_bin:
        try:
            proc = subprocess.run(
                [curl_bin, "-fsS", "--noproxy", "*", "--max-time", str(int(max(3, timeout))), url],
                capture_output=True,
                timeout=timeout + 2,
                check=False,
            )
            if proc.returncode == 0:
                raw_bytes = proc.stdout
        except Exception:
            pass
    if not raw_bytes:
        try:
            sess = requests.Session()
            sess.trust_env = False
            resp = sess.get(url, headers={"User-Agent": UA}, timeout=timeout)
            if resp.status_code == 200:
                raw_bytes = resp.content
        except Exception:
            return {}
    text = raw_bytes.decode("gbk", errors="ignore")
    out: dict[str, list[str]] = {}
    for line in text.strip().splitlines():
        if "~" not in line or '"' not in line:
            continue
        key = line.split("=", 1)[0].replace("v_", "").strip()
        body = line.split('"', 2)[1]
        out[key] = body.split("~")
    return out


def fetch_tencent_a_share_snapshots(codes: list[str]) -> list[dict[str, Any]]:
    """Independent fallback for A-share price, market cap, PE-TTM, PB & turnover via Tencent qt.gtimg.cn."""
    q_map: dict[str, str] = {}
    for code in codes:
        m = re.search(r"(\d{6})", str(code or ""))
        if not m:
            continue
        c = m.group(1)
        prefix = "sh" if c.startswith(("6", "5", "9")) else ("bj" if c.startswith(("4", "8")) else "sz")
        q_map[f"{prefix}{c}"] = c
    parsed = _tencent_quote_raw(list(q_map.keys()))
    rows: list[dict[str, Any]] = []
    for qk, parts in parsed.items():
        if len(parts) < 47:
            continue
        c = q_map.get(qk) or parts[2]
        amt_wan = _to_float(parts[37])
        rows.append({
            "code": _thscode(c),
            "ticker": c,
            "name": str(parts[1] or "").strip(),
            "last_price": _to_float(parts[3]),
            "change_pct": _to_float(parts[32]),
            "market_cap_yi": _to_float(parts[45]),
            "float_cap_yi": _to_float(parts[44]),
            "turnover_yi": round(amt_wan / 10000.0, 2) if amt_wan is not None else None,
            "turnover_rate_pct": _to_float(parts[38]),
            "pe_ttm": _to_float(parts[39]),
            "pe_dynamic": _to_float(parts[52]) if len(parts) > 52 else None,
            "pb": _to_float(parts[46]),
            "revenue_yi": None,
            "revenue_yoy_pct": None,
            "net_profit_yi": None,
            "net_profit_yoy_pct": None,
            "gross_margin_pct": None,
            "net_margin_pct": None,
            "roe_pct": None,
            "main_net_inflow_yi": None,
            "source": "腾讯财经实时行情快照（零积分热备）",
        })
    rows.sort(key=lambda x: float(x.get("market_cap_yi") or 0.0), reverse=True)
    return rows


def fetch_tencent_global_quotes(targets: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """Independent fallback for US/HK global peers via Tencent qt.gtimg.cn (targets: (orig_sym, label, group))."""
    q_to_meta: dict[str, tuple[str, str, str]] = {}
    ordered_q: list[str] = []
    for sym, label, group in targets:
        qt_code = OVERSEAS_SYMBOL_TO_TENCENT.get(sym)
        if not qt_code:
            continue
        q_to_meta[qt_code] = (sym, label, group)
        ordered_q.append(qt_code)
    parsed = _tencent_quote_raw(ordered_q)
    rows: list[dict[str, Any]] = []
    for qt_code in ordered_q:
        parts = parsed.get(qt_code)
        if not parts or len(parts) < 33:
            continue
        close = _to_float(parts[3])
        chg = _to_float(parts[32])
        if close is None:
            continue
        sym, label, group = q_to_meta[qt_code]
        dt_raw = str(parts[30] or "")[:10].replace("/", "-")
        dt_str = dt_raw if re.match(r"\d{4}-\d{2}-\d{2}", dt_raw) else shanghai_now().date().isoformat()
        rows.append({
            "entity": label,
            "symbol": sym,
            "group": group,
            "dates": [dt_str],
            "closes": [f"{close:.2f}"],
            "changes": [f"{chg:+.2f}%" if chg is not None else "--"],
            "change_1d_pct": round(chg, 2) if chg is not None else None,
            "change_20d_pct": None,
            "source": "腾讯全球行情直连（零积分热备）",
        })
    return rows


def fetch_free_stock_rich_snapshots(codes: list[str]) -> list[dict[str, Any]]:
    """Fetch exact price, market cap, PE-TTM, PB, rev/profit YoY, gross margin & ROE (Eastmoney primary + Tencent hot-fallback)."""
    secids = [s for s in dict.fromkeys(_secid(c) for c in codes) if s]
    if not secids:
        return []
    data = _http_get_json(
        "https://push2.eastmoney.com/api/qt/ulist.np/get",
        params={
            "fltt": 2,
            "invt": 2,
            "fields": "f12,f13,f14,f2,f3,f6,f8,f9,f20,f21,f23,f37,f40,f41,f45,f46,f49,f62,f115,f129",
            "secids": ",".join(secids),
        },
        timeout=5.0,
        bypass_proxy=True,
    )
    rows: list[dict[str, Any]] = []
    for r in ((data.get("data") or {}).get("diff")) or []:
        code = str(r.get("f12") or "")
        if not code:
            continue
        mcap = _to_float(r.get("f20"))
        fmcap = _to_float(r.get("f21"))
        amt = _to_float(r.get("f6"))
        rev = _to_float(r.get("f40"))
        np_val = _to_float(r.get("f45"))
        inflow = _to_float(r.get("f62"))
        rows.append({
            "code": _thscode(code),
            "ticker": code,
            "name": str(r.get("f14") or ""),
            "last_price": _to_float(r.get("f2")),
            "change_pct": _to_float(r.get("f3")),
            "market_cap_yi": round(mcap / 1e8, 2) if mcap is not None else None,
            "float_cap_yi": round(fmcap / 1e8, 2) if fmcap is not None else None,
            "turnover_yi": round(amt / 1e8, 2) if amt is not None else None,
            "turnover_rate_pct": _to_float(r.get("f8")),
            "pe_ttm": _to_float(r.get("f115")) or _to_float(r.get("f9")),
            "pe_dynamic": _to_float(r.get("f9")),
            "pb": _to_float(r.get("f23")),
            "revenue_yi": round(rev / 1e8, 2) if rev is not None else None,
            "revenue_yoy_pct": round(_to_float(r.get("f41")), 2) if _to_float(r.get("f41")) is not None else None,
            "net_profit_yi": round(np_val / 1e8, 2) if np_val is not None else None,
            "net_profit_yoy_pct": round(_to_float(r.get("f46")), 2) if _to_float(r.get("f46")) is not None else None,
            "gross_margin_pct": round(_to_float(r.get("f49")), 2) if _to_float(r.get("f49")) is not None else None,
            "net_margin_pct": round(_to_float(r.get("f129")), 2) if _to_float(r.get("f129")) is not None else None,
            "roe_pct": round(_to_float(r.get("f37")), 2) if _to_float(r.get("f37")) is not None else None,
            "main_net_inflow_yi": round(inflow / 1e8, 2) if inflow is not None else None,
            "source": "东方财富实时财务与行情快照（零积分）",
        })
    if not rows:
        return fetch_tencent_a_share_snapshots(codes)
    rows.sort(key=lambda x: float(x.get("market_cap_yi") or 0.0), reverse=True)
    return rows


def _fetch_board_top_members(bk_code: str, limit: int = 10) -> list[str]:
    data = _http_get_json(
        "https://push2.eastmoney.com/api/qt/clist/get",
        params={
            "pn": 1,
            "pz": limit,
            "po": 1,
            "np": 1,
            "fltt": 2,
            "invt": 2,
            "fid": "f20",
            "fs": f"b:{bk_code}+f:!50",
            "fields": "f12,f14,f20",
        },
        timeout=7.0,
        bypass_proxy=True,
    )
    return [str(r.get("f12")) for r in (((data.get("data") or {}).get("diff")) or []) if r.get("f12")]


def _f10_code(code: str) -> str:
    digits = re.search(r"(\d{6})", str(code or ""))
    if not digits:
        return ""
    c = digits.group(1)
    if c.startswith(("6", "5", "9")):
        return f"SH{c}"
    if c.startswith(("4", "8")):
        return f"BJ{c}"
    return f"SZ{c}"


def _parse_f10_period_row(row: dict[str, Any]) -> dict[str, Any]:
    rev = _to_float(row.get("TOTALOPERATEREVE"))
    np_val = _to_float(row.get("PARENTNETPROFIT"))
    return {
        "period": str(row.get("REPORT_DATE_NAME") or str(row.get("REPORT_DATE") or "")[:10]),
        "revenue_yi": round(rev / 1e8, 2) if rev is not None else None,
        "revenue_yoy_pct": round(_to_float(row.get("TOTALOPERATEREVETZ")), 2) if _to_float(row.get("TOTALOPERATEREVETZ")) is not None else None,
        "net_profit_yi": round(np_val / 1e8, 2) if np_val is not None else None,
        "net_profit_yoy_pct": round(_to_float(row.get("PARENTNETPROFITTZ")), 2) if _to_float(row.get("PARENTNETPROFITTZ")) is not None else None,
        "gross_margin_pct": round(_to_float(row.get("XSMLL")), 2) if _to_float(row.get("XSMLL")) is not None else None,
        "net_margin_pct": round(_to_float(row.get("XSJLL")), 2) if _to_float(row.get("XSJLL")) is not None else None,
        "roe_pct": round(_to_float(row.get("ROEJQ")), 2) if _to_float(row.get("ROEJQ")) is not None else None,
        "ocf_to_np": round(_to_float(row.get("NCO_NETPROFIT")), 2) if _to_float(row.get("NCO_NETPROFIT")) is not None else None,
        "debt_ratio_pct": round(_to_float(row.get("ZCFZL")), 2) if _to_float(row.get("ZCFZL")) is not None else None,
    }


def _classify_profit_cycle(annual: list[dict[str, Any]], quarterly: list[dict[str, Any]]) -> dict[str, Any]:
    """Quantitatively classify margin trajectory, cash quality & profit cycle stage."""
    gms = [r["gross_margin_pct"] for r in annual if r.get("gross_margin_pct") is not None]
    q_gms = [r["gross_margin_pct"] for r in quarterly if r.get("gross_margin_pct") is not None]
    latest_gm = q_gms[0] if q_gms else (gms[0] if gms else None)
    base_gm = gms[-1] if len(gms) >= 2 else (q_gms[-1] if len(q_gms) >= 2 else None)
    gm_delta = round(latest_gm - base_gm, 2) if (latest_gm is not None and base_gm is not None) else None

    if gm_delta is None:
        margin_trend = "样本不足"
    elif gm_delta >= 1.5:
        margin_trend = f"盈利扩张（毛利率较基期 +{gm_delta:.2f}pp）"
    elif gm_delta <= -1.5:
        margin_trend = f"盈利承压（毛利率较基期 {gm_delta:.2f}pp）"
    else:
        margin_trend = f"毛利率平稳（变化 {gm_delta:+.2f}pp）"

    latest_rev_yoy = (quarterly[0].get("revenue_yoy_pct") if quarterly else None) or (annual[0].get("revenue_yoy_pct") if annual else None)
    latest_np_yoy = (quarterly[0].get("net_profit_yoy_pct") if quarterly else None) or (annual[0].get("net_profit_yoy_pct") if annual else None)
    if latest_rev_yoy is not None and latest_np_yoy is not None:
        if latest_rev_yoy >= 15 and latest_np_yoy >= latest_rev_yoy and (gm_delta is None or gm_delta >= -0.5):
            cycle_stage = "量价齐升 / 盈利弹性释放"
        elif latest_rev_yoy >= 15 and (latest_np_yoy < latest_rev_yoy - 10 or (gm_delta is not None and gm_delta <= -1.5)):
            cycle_stage = "放量但增收不增利 / 价格竞争"
        elif latest_rev_yoy < 0 and latest_np_yoy < 0:
            cycle_stage = "周期下行 / 业绩收缩"
        elif latest_rev_yoy < 10 and latest_np_yoy >= 15:
            cycle_stage = "降本增效 / 利润修复"
        else:
            cycle_stage = "稳健增长 / 格局均衡"
    else:
        cycle_stage = "待财报补充"

    ocf_vals = [r["ocf_to_np"] for r in annual[:2] if r.get("ocf_to_np") is not None]
    avg_ocf_np = round(sum(ocf_vals) / len(ocf_vals), 2) if ocf_vals else None
    if avg_ocf_np is None:
        cash_quality = "未披露"
    elif avg_ocf_np >= 0.8:
        cash_quality = f"现金流优质（近2年均净现比 {avg_ocf_np:.2f}）"
    elif avg_ocf_np >= 0.5:
        cash_quality = f"现金流中性（近2年均净现比 {avg_ocf_np:.2f}）"
    else:
        cash_quality = f"现金流偏弱（近2年均净现比 {avg_ocf_np:.2f}，警惕应收/存货占款）"

    return {
        "gm_delta_pp": gm_delta,
        "margin_trend": margin_trend,
        "cycle_stage": cycle_stage,
        "avg_ocf_to_np": avg_ocf_np,
        "cash_quality": cash_quality,
    }


def fetch_free_stock_financial_trends(
    companies: list[dict[str, Any]],
    *,
    max_companies: int = 5,
) -> list[dict[str, Any]]:
    """Fetch 3-year annual + latest 4-period financial trends for top A-share chain leaders (zero quota)."""
    targets = [c for c in companies if c.get("ticker") or c.get("code")][:max_companies]
    if not targets:
        return []

    def _pull_one(comp: dict[str, Any]) -> dict[str, Any] | None:
        raw_code = str(comp.get("ticker") or comp.get("code") or "")
        fcode = _f10_code(raw_code)
        if not fcode:
            return None
        ann_data = _http_get_json(
            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew",
            params={"type": 1, "code": fcode},
            timeout=7.0,
            bypass_proxy=True,
        )
        all_data = _http_get_json(
            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew",
            params={"type": 0, "code": fcode},
            timeout=7.0,
            bypass_proxy=True,
        )
        annual = [_parse_f10_period_row(r) for r in (ann_data.get("data") or [])[:3]]
        quarterly = [_parse_f10_period_row(r) for r in (all_data.get("data") or [])[:4]]
        if not annual and not quarterly:
            return None
        diag = _classify_profit_cycle(annual, quarterly)
        return {
            "code": comp.get("code") or _thscode(raw_code),
            "name": comp.get("name") or raw_code,
            "market_cap_yi": comp.get("market_cap_yi"),
            "annual_3y": annual,
            "recent_4_periods": quarterly,
            "diagnosis": diag,
            "source": "东方财富 F10 财务主要指标（近3年+近4期，零积分）",
        }

    with ThreadPoolExecutor(max_workers=min(5, len(targets))) as pool:
        rows = [r for r in pool.map(_pull_one, targets) if r is not None]
    return rows


def _extract_high_density_excerpt(text: str, max_chars: int = 900) -> str:
    """Keep dense, number-rich thesis paragraphs from brokerage report full text."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    # Split into sentences and score by presence of hard numbers / industry keywords
    sentences = [s.strip() for s in re.split(r"(?<=[。！？；])", cleaned) if len(s.strip()) >= 8]
    if not sentences:
        return cleaned[:max_chars] + "…"
    key_terms = ("同比", "环比", "亿", "%", "市场", "空间", "出货", "渗透率", "产能", "扩产", "份额", "市占率", "价格", "订单", "毛利率", "净利", "预测", "EPS", "PE", "维持", "预计")
    picked: list[tuple[int, str]] = []
    # Always include first 2 lead sentences (core thesis)
    used_idx: set[int] = set()
    budget = 0
    for i, sent in enumerate(sentences[:2]):
        picked.append((i, sent))
        used_idx.add(i)
        budget += len(sent)
    scored = []
    for i, sent in enumerate(sentences[2:], start=2):
        score = sum(2 for kw in key_terms if kw in sent) + (2 if re.search(r"\d+(?:\.\d+)?%", sent) else 0)
        scored.append((score, i, sent))
    scored.sort(key=lambda x: (-x[0], x[1]))
    for _sc, i, sent in scored:
        if budget + len(sent) > max_chars:
            continue
        picked.append((i, sent))
        used_idx.add(i)
        budget += len(sent)
        if budget >= max_chars - 60:
            break
    picked.sort(key=lambda x: x[0])
    out = "".join(s for _, s in picked)
    return out[:max_chars] + ("…" if len(cleaned) > len(out) else "")


def _fetch_eastmoney_report_fulltext(info_code: str, *, is_industry: bool = False) -> dict[str, Any]:
    """Fetch full report thesis text & PDF link from Eastmoney zw_stock / zw_industry detail page."""
    if not info_code:
        return {}
    page = "zw_industry.jshtml" if is_industry else "zw_stock.jshtml"
    url = f"https://data.eastmoney.com/report/{page}?infocode={urllib.parse.quote(info_code)}"
    html = _http_get_text(url, timeout=8.0, bypass_proxy=True, retries=2)
    if not html:
        return {}
    pdf_links = re.findall(r"https?://pdf\.dfcfw\.com/pdf/[^\"'\s<>]+\.pdf", html)
    pdf_url = pdf_links[0] if pdf_links else ""
    body_text = ""
    for pat in (
        r'<div[^>]*class="[^"]*(?:ctx-content|newsContent)[^"]*"[^>]*>(.*?)</div>',
        r'<div[^>]*id="ContentBody"[^>]*>(.*?)</div>',
    ):
        m = re.search(pat, html, re.S)
        if m:
            raw = re.sub(r"<script[^>]*>.*?</script>", " ", m.group(1), flags=re.S)
            raw = re.sub(r"<style[^>]*>.*?</style>", " ", raw, flags=re.S)
            raw = re.sub(r"<[^>]+>", " ", raw)
            body_text = re.sub(r"\s+", " ", raw).strip()
            if len(body_text) >= 60:
                break
    if not body_text:
        return {"pdf_url": pdf_url, "detail_url": url}
    return {
        "fulltext_excerpt": _extract_high_density_excerpt(body_text, max_chars=900),
        "fulltext_chars": len(body_text),
        "pdf_url": pdf_url,
        "detail_url": url,
    }


def _search_eastmoney_reports_by_keyword(chain_name: str, *, limit: int = 8) -> list[dict[str, Any]]:
    """Search Eastmoney research reports directly by chain keyword (great for niche chains)."""
    tokens = [t.strip() for t in re.split(r"[/、,，\s]+", chain_name) if len(t.strip()) >= 2] or [chain_name]
    raw = _http_get_text(
        "https://search-api-web.eastmoney.com/search/jsonp",
        params={
            "cb": "j",
            "param": json.dumps({
                "uid": "",
                "keyword": chain_name,
                "type": ["researchReport"],
                "client": "web",
                "clientType": "web",
                "clientVersion": "curr",
                "param": {"researchReport": {"pageIndex": 1, "pageSize": limit}},
            }, ensure_ascii=False),
        },
        timeout=7.0,
        bypass_proxy=True,
    )
    if not raw or "(" not in raw:
        return []
    try:
        obj = json.loads(raw[raw.find("(") + 1 : raw.rfind(")")])
        rows = (obj.get("result") or {}).get("researchReport") or []
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        title = re.sub(r"<[^>]+>", "", str(r.get("title") or "")).strip()
        if not title:
            continue
        if not any(t.lower() in title.lower() for t in tokens):
            continue
        info_code = str(r.get("infoCode") or r.get("encodeUrl") or "")
        url_str = str(r.get("url") or "")
        if not info_code and "infocode=" in url_str.lower():
            m = re.search(r"infocode=([A-Za-z0-9_]+)", url_str, re.I)
            if m:
                info_code = m.group(1)
        is_ind = "industry" in url_str.lower() or not str(r.get("securityCode") or "").strip()
        out.append({
            "kind": "关键词深度研报" if is_ind else "关键词公司研报",
            "date": str(r.get("date") or r.get("publishDate") or "")[:10],
            "org": str(r.get("orgSName") or r.get("orgName") or r.get("source") or "券商研报"),
            "stock_name": str(r.get("securityName") or ""),
            "stock_code": str(r.get("securityCode") or ""),
            "industry_name": str(r.get("industryName") or chain_name),
            "rating": str(r.get("rating") or ""),
            "eps_this_year": None,
            "pe_this_year": None,
            "eps_next_year": None,
            "pe_next_year": None,
            "title": title[:140],
            "info_code": info_code,
            "_is_industry": is_ind,
        })
    return out


def _enrich_reports_with_fulltext(
    reports: list[dict[str, Any]],
    chain_name: str,
    *,
    max_read: int = 4,
) -> list[dict[str, Any]]:
    """Concurrently read & extract dense thesis excerpts for the top brokerage reports."""
    if not reports:
        return []
    tokens = [t.strip().lower() for t in re.split(r"[/、,，\s]+", chain_name) if len(t.strip()) >= 2] or [chain_name.lower()]

    def _priority(rep: dict[str, Any]) -> tuple[int, str]:
        title_l = str(rep.get("title") or "").lower()
        score = 0
        if any(t in title_l for t in tokens):
            score += 4
        if any(kw in title_l for kw in ("深度", "专题", "首次覆盖", "行业", "空间", "景气", "展望")):
            score += 3
        if rep.get("kind") in ("行业专题研报", "关键词深度研报"):
            score += 2
        if not rep.get("info_code"):
            score -= 10
        return (-score, "" if not rep.get("date") else rep["date"])

    ranked_indices = sorted(
        [i for i, r in enumerate(reports) if r.get("info_code")],
        key=lambda i: (_priority(reports[i])[0], -(int(re.sub(r"\D", "", str(reports[i].get("date") or "0")) or "0"))),
    )[:max_read]

    def _read_idx(idx: int) -> tuple[int, dict[str, Any]]:
        rep = reports[idx]
        is_ind = bool(rep.get("_is_industry")) or rep.get("kind") in ("行业专题研报", "关键词深度研报") or not rep.get("stock_code")
        detail = _fetch_eastmoney_report_fulltext(str(rep.get("info_code") or ""), is_industry=is_ind)
        return idx, detail

    if ranked_indices:
        with ThreadPoolExecutor(max_workers=min(4, len(ranked_indices))) as pool:
            for idx, detail in pool.map(_read_idx, ranked_indices):
                if detail.get("fulltext_excerpt"):
                    reports[idx]["fulltext_excerpt"] = detail["fulltext_excerpt"]
                    reports[idx]["fulltext_chars"] = detail.get("fulltext_chars") or len(detail["fulltext_excerpt"])
                    reports[idx]["pdf_url"] = detail.get("pdf_url") or ""
                    reports[idx]["detail_url"] = detail.get("detail_url") or ""
                    reports[idx]["has_fulltext"] = True
    return reports


def _fetch_reports_for_chain_and_leaders(
    chain_name: str,
    leader_tickers: list[str],
    *,
    days: int = 90,
    now: datetime | str | None = None,
    read_fulltext: bool = True,
) -> list[dict[str, Any]]:
    current = shanghai_now(now)
    begin = (current - timedelta(days=days)).strftime("%Y-%m-%d")
    end = current.strftime("%Y-%m-%d")
    reports: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(rows: list[dict[str, Any]], kind: str, *, is_industry: bool = False) -> None:
        for r in rows:
            title = str(r.get("title") or "").strip()
            if not title or title[:35] in seen:
                continue
            seen.add(title[:35])
            reports.append({
                "kind": kind,
                "date": str(r.get("publishDate") or r.get("date") or "")[:10],
                "org": str(r.get("orgSName") or r.get("orgName") or r.get("org") or ""),
                "stock_name": str(r.get("stockName") or r.get("stock_name") or ""),
                "stock_code": str(r.get("stockCode") or r.get("stock_code") or ""),
                "industry_name": str(r.get("industryName") or r.get("industry_name") or ""),
                "rating": str(r.get("emRatingName") or r.get("rating") or ""),
                "eps_this_year": r.get("predictThisYearEps") if "predictThisYearEps" in r else r.get("eps_this_year"),
                "pe_this_year": r.get("predictThisYearPe") if "predictThisYearPe" in r else r.get("pe_this_year"),
                "eps_next_year": r.get("predictNextYearEps") if "predictNextYearEps" in r else r.get("eps_next_year"),
                "pe_next_year": r.get("predictNextYearPe") if "predictNextYearPe" in r else r.get("pe_next_year"),
                "title": title[:140],
                "info_code": str(r.get("infoCode") or r.get("info_code") or ""),
                "_is_industry": is_industry or bool(r.get("_is_industry")),
            })

    # 1. Leader company brokerage reports (contain consensus EPS/PE & core thesis)
    def _pull_stock_rep(ticker: str) -> list[dict[str, Any]]:
        d = _http_get_json(
            "https://reportapi.eastmoney.com/report/list",
            params={"code": ticker, "pageSize": 4, "pageNo": 1, "qType": 0, "beginTime": begin, "endTime": end},
            timeout=7.0,
        )
        return d.get("data") or []

    with ThreadPoolExecutor(max_workers=min(5, max(1, len(leader_tickers[:5])))) as pool:
        for rows in pool.map(_pull_stock_rep, leader_tickers[:5]):
            _add(rows, "龙头公司研报", is_industry=False)

    # 2. Broad industry reports filtered by chain tokens
    tokens = [tok.strip() for tok in re.split(r"[/、,，\s]+", chain_name) if len(tok.strip()) >= 2]
    ind_data = _http_get_json(
        "https://reportapi.eastmoney.com/report/list",
        params={"industryCode": "*", "pageSize": 60, "pageNo": 1, "qType": 1, "beginTime": begin, "endTime": end},
        timeout=8.0,
    )
    matched_ind = [
        r for r in (ind_data.get("data") or [])
        if any(
            t.lower() in f"{r.get('title','')} {r.get('industryName','')}".lower()
            for t in (tokens or [chain_name])
        )
    ]
    _add(matched_ind[:12], "行业专题研报", is_industry=True)

    # 3. Keyword search across Eastmoney research reports (captures niche & deep-dive reports)
    kw_reps = _search_eastmoney_reports_by_keyword(chain_name, limit=8)
    for kr in kw_reps:
        _add([kr], str(kr.get("kind") or "关键词深度研报"), is_industry=bool(kr.get("_is_industry")))

    reports.sort(key=lambda x: x.get("date") or "", reverse=True)
    top_reports = reports[:20]
    if read_fulltext:
        top_reports = _enrich_reports_with_fulltext(top_reports, chain_name, max_read=4)
    for r in top_reports:
        r.pop("_is_industry", None)
    return top_reports


GAP_DIMENSIONS: tuple[dict[str, Any], ...] = (
    {
        "key": "tam_penetration",
        "label": "市场空间 / 出货量 / 渗透率",
        "signals": ("市场规模", "市场空间", "出货量", "渗透率", "cagr", "亿美元", "万台", "万只", "gwh", "装机量", "需求量"),
        "query_suffix": "市场规模",
    },
    {
        "key": "supply_price_cycle",
        "label": "供给产能 / 扩产节奏 / 价格走势",
        "signals": ("产能", "扩产", "排产", "涨价", "降价", "均价", "asp", "资本开支", "capex", "供需", "紧缺"),
        "query_suffix": "产能 扩产",
    },
    {
        "key": "competition_share",
        "label": "竞争格局 / 市占率 / 国产替代",
        "signals": ("市占率", "市场份额", "份额", "竞争格局", "国产替代", "cr3", "cr5", "集中度", "全球第一", "龙头份额"),
        "query_suffix": "市占率",
    },
    {
        "key": "tech_roadmap",
        "label": "技术路线 / 代际演进 / 良率瓶颈",
        "signals": ("技术路线", "迭代", "升级", "良率", "下一代", "突破", "量产", "瓶颈", "替代路线"),
        "query_suffix": "技术路线",
    },
)


def audit_and_enrich_chain_gaps(
    chain_name: str,
    constituents: list[dict[str, Any]],
    reports: list[dict[str, Any]],
    news: list[dict[str, Any]],
    financial_trends: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pass 2 Agentic gap audit & targeted enrichment loop.

    Inspects Pass 1 evidence across 4 fundamental dimensions + leader coverage.
    For any gap (fewer than 2 signal hits), executes targeted secondary searches and
    extracts ticker mentions to backfill missing A-share leaders for niche chains.
    """
    tokens = [t.strip().lower() for t in re.split(r"[/、,，\s]+", chain_name) if len(t.strip()) >= 2] or [chain_name.lower()]

    # Build searchable Pass 1 evidence corpus
    corpus_chunks: list[str] = []
    for r in reports:
        txt = f"{r.get('title', '')} {r.get('fulltext_excerpt', '')}".strip()
        if txt:
            corpus_chunks.append(txt.lower())
    for n in news:
        txt = f"{n.get('title', '')} {n.get('summary', '')}".strip()
        if txt:
            corpus_chunks.append(txt.lower())

    # 1. Check fundamental dimension coverage
    pass1_gaps: list[dict[str, Any]] = []
    coverage_report: dict[str, dict[str, Any]] = {}
    for dim in GAP_DIMENSIONS:
        hits = sum(1 for chunk in corpus_chunks if any(sig in chunk for sig in dim["signals"]))
        coverage_report[dim["key"]] = {"label": dim["label"], "pass1_hits": hits, "pass2_added": 0}
        if hits < 2:
            pass1_gaps.append(dim)

    # 2. Run Pass 2 targeted searches concurrently only for detected gaps
    pass2_evidence: dict[str, list[dict[str, Any]]] = {}
    pass2_queries: list[str] = []
    pass2_added_total = 0

    def _run_gap_search(dim: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        q = f"{chain_name} {dim['query_suffix']}"
        raw_items = fetch_free_eastmoney_news([q], limit_per_kw=8, max_total=8)
        # Strict relevance + signal filter so secondary search stays high-signal
        filtered: list[dict[str, Any]] = []
        for art in raw_items:
            blob = f"{art.get('title', '')} {art.get('summary', '')}".lower()
            has_topic = any(t in blob for t in tokens)
            has_signal = any(sig in blob for sig in dim["signals"])
            if has_topic and has_signal:
                filtered.append(art)
        if not filtered:
            filtered = [art for art in raw_items if any(t in f"{art.get('title','')} {art.get('summary','')}".lower() for t in tokens)][:3]
        return dim["key"], filtered[:5]

    if pass1_gaps:
        pass2_queries = [f"{chain_name} {d['query_suffix']}" for d in pass1_gaps]
        with ThreadPoolExecutor(max_workers=min(4, len(pass1_gaps))) as pool:
            for dim_key, items in pool.map(_run_gap_search, pass1_gaps):
                if items:
                    pass2_evidence[dim_key] = items
                    coverage_report[dim_key]["pass2_added"] = len(items)
                    pass2_added_total += len(items)

    # 3. Niche-chain leader backfill with triple verification (code + name co-occurrence + chain-relevant document)
    backfilled_companies: list[dict[str, Any]] = []
    backfilled_trends: list[dict[str, Any]] = []
    rejected_backfill_codes: list[str] = []
    if len(constituents) < 4:
        existing_tickers = {str(c.get("ticker") or "") for c in constituents}
        code_counts: dict[str, int] = {}
        code_contexts: dict[str, list[str]] = {}
        report_explicit_codes: set[str] = set()

        def _collect_from_doc(blob: str, explicit_code: str = "") -> None:
            blob_l = blob.lower()
            if not any(tok in blob_l for tok in tokens):
                return
            if explicit_code and explicit_code not in existing_tickers and re.fullmatch(r"(?:000|001|002|003|300|301|600|601|603|605|688|689)\d{3}", explicit_code):
                report_explicit_codes.add(explicit_code)
                code_counts[explicit_code] = code_counts.get(explicit_code, 0) + 2
                code_contexts.setdefault(explicit_code, []).append(blob)
            for m in re.findall(r"(?<!\d)((?:000|001|002|003|300|301|600|601|603|605|688|689)\d{3})(?!\d)", blob):
                if m not in existing_tickers:
                    code_counts[m] = code_counts.get(m, 0) + 1
                    code_contexts.setdefault(m, []).append(blob)

        for r in reports:
            _collect_from_doc(
                f"{r.get('stock_code','')} {r.get('stock_name','')} {r.get('industry_name','')} {r.get('title','')} {r.get('fulltext_excerpt','')}",
                explicit_code=str(r.get("stock_code") or "").strip(),
            )
        for n in news:
            _collect_from_doc(f"{n.get('title','')} {n.get('summary','')}")
        for ev_list in pass2_evidence.values():
            for e in ev_list:
                _collect_from_doc(f"{e.get('title','')} {e.get('summary','')}")

        candidate_codes = [c for c, _ in sorted(code_counts.items(), key=lambda kv: -kv[1])[:8]]
        if candidate_codes:
            fetched_cands = fetch_free_stock_rich_snapshots(candidate_codes)
            for comp in fetched_cands:
                ticker = str(comp.get("ticker") or "")
                cname = str(comp.get("name") or "").strip()
                mcap = comp.get("market_cap_yi")
                if not ticker or not cname or not (isinstance(mcap, (int, float)) and mcap > 0):
                    rejected_backfill_codes.append(ticker or "unknown")
                    continue
                ctxs = " ".join(code_contexts.get(ticker) or [])
                clean_name = re.sub(r"^(?:\*?ST|S\*?ST|N|C)", "", cname)
                name_cooccurs = bool(clean_name and len(clean_name) >= 2 and (clean_name in ctxs or clean_name[:2] in ctxs))
                explicit_rep = ticker in report_explicit_codes
                # Require either explicit brokerage report stock_code match OR name+code co-occurrence in chain-relevant text
                if explicit_rep or name_cooccurs:
                    comp["backfilled"] = True
                    comp["backfill_verification"] = "研报代码+赛道匹配" if explicit_rep else "代码与公司名在赛道文中共同出现"
                    backfilled_companies.append(comp)
                else:
                    rejected_backfill_codes.append(f"{ticker}({cname})")
            if backfilled_companies and len(financial_trends) < 3:
                backfilled_trends = fetch_free_stock_financial_trends(backfilled_companies, max_companies=max(1, 5 - len(financial_trends)))

    remaining_gaps = [
        info["label"]
        for info in coverage_report.values()
        if (info["pass1_hits"] + info["pass2_added"]) < 2
    ]

    return {
        "pass1_gap_labels": [d["label"] for d in pass1_gaps],
        "pass2_triggered": bool(pass1_gaps) or bool(backfilled_companies),
        "pass2_queries": pass2_queries,
        "pass2_added_count": pass2_added_total,
        "pass2_evidence": pass2_evidence,
        "backfilled_companies": backfilled_companies,
        "rejected_backfill_codes": rejected_backfill_codes,
        "backfilled_trends": backfilled_trends,
        "dimension_coverage": coverage_report,
        "remaining_gaps": remaining_gaps,
    }


def resolve_chain_entities(chain_name: str) -> dict[str, Any]:
    """3-layer entity resolver for any industry chain: curated anchors + live board match + report discovery."""
    name_clean = str(chain_name or "").strip()
    lower_name = name_clean.lower()
    tokens = [t.strip() for t in re.split(r"[/、,，\s]+", name_clean) if len(t.strip()) >= 2] or [name_clean]

    anchor = None
    for item in CHAIN_KNOWLEDGE_ANCHORS:
        if any(kw.lower() in lower_name or lower_name in kw.lower() for kw in item["keywords"]):
            anchor = item
            break

    # Fetch live boards (industry + top concept pages) to locate matching board snapshot
    matched_boards: list[dict[str, Any]] = []
    search_terms = list(tokens)
    if anchor:
        search_terms.extend(anchor["board_aliases"])
        search_terms.extend(anchor["keywords"])

    for btype, pages in (("industry", 2), ("concept", 3)):
        boards = fetch_eastmoney_all_boards(btype, max_pages=pages)
        if not boards and btype == "industry":
            # push2 transiently rate-limited -> skip concept board crawl immediately; use anchors + Tencent/F10 fallback
            break
        for b in boards:
            bn = b["name"].lower()
            if any(term.lower() in bn or bn in term.lower() for term in search_terms if len(term) >= 2):
                matched_boards.append({**b, "board_type": btype})
        if matched_boards and btype == "industry" and not anchor:
            break

    # Prioritize exact/alias matches
    matched_boards.sort(
        key=lambda b: (
            0 if any(b["name"] == t for t in search_terms) else 1,
            -(b.get("amount_yi") or 0.0),
        )
    )
    primary_board = matched_boards[0] if matched_boards else None

    a_tickers: list[str] = []
    if anchor:
        a_tickers.extend(anchor["a_shares"])
    if primary_board:
        a_tickers.extend(_fetch_board_top_members(primary_board["code"], limit=10))
    # Deduplicate preserving order
    a_tickers = list(dict.fromkeys(a_tickers))[:10]

    overseas_targets = list(anchor["overseas"]) if anchor else [
        ("^IXIC", "纳斯达克"), ("^SOX", "费城半导体"), ("^HSTECH", "恒生科技"), ("NVDA", "英伟达"),
    ]
    return {
        "chain_name": name_clean,
        "primary_board": primary_board,
        "matched_boards": matched_boards[:5],
        "a_tickers": a_tickers,
        "overseas_targets": overseas_targets,
    }


def fetch_free_industry_chain_bundle(chain_name: str, *, now: datetime | str | None = None) -> dict[str, Any]:
    """Two-pass zero-quota industry chain research engine.

    Pass 1 (concurrent):
      - Live board & top-10 A-share leader valuation/financial snapshots
      - 3-year annual + 4-period historical financial trends & profit-cycle diagnosis for top 5 leaders
      - 90d brokerage reports + full-text extraction of top 4 deep-dive/leader reports
      - 30d multi-query real-time industry news (Tier 0)
      - Direct overseas peer quotes (Eastmoney global + Yahoo fallback)
    Pass 2 (agentic gap-driven enrichment):
      - Audits TAM/penetration, supply/price cycle, competition/share, tech roadmap & leader coverage
      - Runs targeted secondary searches for any weak dimension & backfills niche-chain A-share leaders
    """
    current = shanghai_now(now)
    resolved = resolve_chain_entities(chain_name)

    def _fetch_overseas_peers() -> list[dict[str, Any]]:
        em_targets = [
            (OVERSEAS_SYMBOL_TO_EM_SECID[sym], f"{label} ({sym})", "海外对标")
            for sym, label in resolved["overseas_targets"]
            if sym in OVERSEAS_SYMBOL_TO_EM_SECID
        ]
        rows = fetch_eastmoney_global_quotes(em_targets)
        if rows:
            return rows
        t_targets = [(sym, f"{label} ({sym})", "海外对标") for sym, label in resolved["overseas_targets"]]
        return fetch_tencent_global_quotes(t_targets)

    # Pass 1: concurrent multi-channel collection
    chain_tokens = [t.strip().lower() for t in re.split(r"[/、,，\s]+", chain_name) if len(t.strip()) >= 2] or [chain_name.lower()]

    def _fetch_filtered_chain_news() -> list[dict[str, Any]]:
        raw = fetch_free_eastmoney_news(
            [
                f"{chain_name}",
                f"{chain_name} 产能",
                f"{chain_name} 订单",
            ],
            limit_per_kw=8,
            max_total=24,
        )
        relevant = [
            n for n in raw
            if any(tok in f"{n.get('title','')} {n.get('summary','')}".lower() for tok in chain_tokens)
        ]
        return (relevant or raw)[:18]

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_constituents = pool.submit(fetch_free_stock_rich_snapshots, resolved["a_tickers"])
        f_reports = pool.submit(
            _fetch_reports_for_chain_and_leaders,
            chain_name,
            resolved["a_tickers"],
            now=current,
            read_fulltext=True,
        )
        f_news = pool.submit(_fetch_filtered_chain_news)
        f_overseas = pool.submit(_fetch_overseas_peers)

        constituents = f_constituents.result()
        reports = f_reports.result()
        news = f_news.result()
        overseas = f_overseas.result()

    # Fetch 3-year + 4-period historical financial trends for top 5 A-share leaders
    financial_trends = fetch_free_stock_financial_trends(constituents, max_companies=5)

    # Backfill latest financial ratios into constituents if quotes came from Tencent hot-fallback
    trend_by_code = {str(tr.get("code") or ""): tr for tr in financial_trends}
    for comp in constituents:
        tr = trend_by_code.get(str(comp.get("code") or ""))
        if not tr:
            continue
        latest_p = (tr.get("recent_4_periods") or tr.get("annual_3y") or [None])[0]
        if not latest_p:
            continue
        for field in ("revenue_yi", "revenue_yoy_pct", "net_profit_yi", "net_profit_yoy_pct", "gross_margin_pct", "net_margin_pct", "roe_pct"):
            if comp.get(field) is None and latest_p.get(field) is not None:
                comp[field] = latest_p[field]

    # Pass 2: agentic gap audit & targeted enrichment
    gap_enrichment = audit_and_enrich_chain_gaps(
        chain_name,
        constituents,
        reports,
        news,
        financial_trends,
    )
    if gap_enrichment.get("backfilled_companies"):
        seen_t = {c.get("ticker") for c in constituents}
        for comp in gap_enrichment["backfilled_companies"]:
            if comp.get("ticker") not in seen_t:
                constituents.append(comp)
                seen_t.add(comp.get("ticker"))
        constituents.sort(key=lambda x: float(x.get("market_cap_yi") or 0.0), reverse=True)
    if gap_enrichment.get("backfilled_trends"):
        seen_tr = {t.get("code") for t in financial_trends}
        for tr in gap_enrichment["backfilled_trends"]:
            if tr.get("code") not in seen_tr:
                financial_trends.append(tr)
                seen_tr.add(tr.get("code"))

    # Compute sector aggregates from final leaders list
    pe_vals = [c["pe_ttm"] for c in constituents if isinstance(c.get("pe_ttm"), (int, float)) and 0 < c["pe_ttm"] < 300]
    median_pe = round(sorted(pe_vals)[len(pe_vals) // 2], 2) if pe_vals else None
    total_mcap = round(sum(float(c.get("market_cap_yi") or 0.0) for c in constituents), 1)
    avg_chg = round(sum(float(c.get("change_pct") or 0.0) for c in constituents) / len(constituents), 2) if constituents else None
    fulltext_count = sum(1 for r in reports if r.get("has_fulltext"))

    # Derive real market trade date (never forge Sunday/holiday fetch date as market data_as_of)
    cn_trade_date = latest_cn_closed_trading_day(current).isoformat()
    ovs_dates = [d for o in overseas for d in (o.get("dates") or []) if d]
    ovs_as_of = max(ovs_dates) if ovs_dates else cn_trade_date
    rep_dates = [str(r.get("date") or "")[:10] for r in reports if r.get("date")]
    rep_as_of = max(rep_dates) if rep_dates else cn_trade_date
    news_dates = [str(n.get("published_at") or "")[:10] for n in news if n.get("published_at")]
    news_as_of = max(news_dates) if news_dates else current.date().isoformat()

    return {
        "chain_name": chain_name,
        "fetched_at": current.isoformat(timespec="seconds"),
        "date": cn_trade_date,
        "data_as_of": cn_trade_date,
        "market": {
            "data_as_of": cn_trade_date,
            "primary_board": resolved["primary_board"],
            "related_boards": resolved["matched_boards"],
            "leader_count": len(constituents),
            "leaders_total_mcap_yi": total_mcap,
            "leaders_median_pe_ttm": median_pe,
            "leaders_avg_change_pct": avg_chg,
            "source": "东方财富免费板块与成分实时汇总（零积分）",
        },
        "constituents": {
            "data_as_of": cn_trade_date,
            "count": len(constituents),
            "companies": constituents,
            "financial_trends": financial_trends,
            "source": "东方财富实时市值/估值/财务快照 + F10 近3年及近4期财务趋势（零积分）",
        },
        "reports": {
            "data_as_of": rep_as_of,
            "count": len(reports),
            "fulltext_count": fulltext_count,
            "items": reports,
            "source": f"东方财富近90天券商研报 + Top {fulltext_count} 篇正文自动精读（零积分）",
        },
        "news": {
            "data_as_of": news_as_of,
            "count": len(news),
            "items": news,
            "gap_enrichment": {
                "pass1_gap_labels": gap_enrichment["pass1_gap_labels"],
                "pass2_triggered": gap_enrichment["pass2_triggered"],
                "pass2_queries": gap_enrichment["pass2_queries"],
                "pass2_added_count": gap_enrichment["pass2_added_count"],
                "pass2_evidence": gap_enrichment["pass2_evidence"],
                "dimension_coverage": gap_enrichment["dimension_coverage"],
                "remaining_gaps": gap_enrichment["remaining_gaps"],
                "backfilled_leader_count": len(gap_enrichment.get("backfilled_companies") or []),
                "rejected_backfill_codes": gap_enrichment.get("rejected_backfill_codes") or [],
            },
            "source": "东方财富实时产业新闻检索 + Pass 2 缺口定向二次补搜（Tier 0 零积分）",
        },
        "overseas": {
            "data_as_of": ovs_as_of,
            "count": len(overseas),
            "items": overseas,
            "source": "东方财富全球行情直连（零积分）",
        },
    }
