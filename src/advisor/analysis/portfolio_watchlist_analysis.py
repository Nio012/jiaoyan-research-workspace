def summarize_watchlist(items: list[dict]) -> dict:
    return {"count": len(items), "high_attention": [x["code"] for x in items if x.get("conclusion", {}).get("attention_level") == "高"]}
