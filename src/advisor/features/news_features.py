def news_score(events: list[dict]) -> float:
    direction = {"正面": 1, "中性": 0, "负面": -1}
    return max(0.0, min(100.0, 50 + 10 * sum(direction.get(e.get("direction"), 0) for e in events)))
