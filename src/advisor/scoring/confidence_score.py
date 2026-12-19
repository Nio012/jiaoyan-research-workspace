def confidence_score(required: int, available: int) -> tuple[float, str]:
    value = max(0.0, min(100.0, available / max(required, 1) * 100))
    return value, "高" if value >= 80 else "中" if value >= 55 else "低"

