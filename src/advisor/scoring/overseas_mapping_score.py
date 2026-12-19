MAPPINGS = {
    "半导体": ["SOXX", "SMH"], "AI 算力": ["QQQ", "XLK"], "光模块 / CPO": ["QQQ", "SMH"],
    "新能源车": ["TSLA", "LIT"], "锂电池": ["LIT", "TSLA"], "光伏": ["TAN", "ICLN"],
    "创新药": ["XBI", "IBB"], "医疗器械": ["XLV"], "黄金": ["GLD"], "有色金属": ["CPER", "GLD"],
    "石油石化": ["USO", "XLE"], "银行": ["XLF", "KRE"]
}


def map_overseas(latest_returns: dict[str, float]) -> list[dict]:
    result = []
    for industry, tickers in MAPPINGS.items():
        present = [latest_returns[t] for t in tickers if t in latest_returns]
        if not present:
            continue
        value = sum(present) / len(present)
        result.append({"a_share_industry": industry, "overseas_tickers": tickers, "return": round(value, 4), "direction": "正面" if value > 0.005 else "负面" if value < -0.005 else "中性", "confidence": "中", "risk_note": "海外表现仅作映射信号，不构成 A 股直接交易依据"})
    return result

