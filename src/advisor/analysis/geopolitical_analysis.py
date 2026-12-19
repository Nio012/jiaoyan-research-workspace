from __future__ import annotations

import json
from pathlib import Path


EVENT_RULES = [
    {
        "id": "us_iran_swiss_talks",
        "keywords": ["美国与伊朗在瑞士", "美伊", "瑞士", "谈判"],
        "event_type": "国际谈判",
        "summary": "有报道称美国与伊朗在瑞士启动谈判。",
        "assets": ["原油", "黄金", "航运", "全球风险偏好"],
        "a_share_mapping": ["石油石化", "黄金", "航运港口", "化工"],
        "direction": "若谈判缓和则风险偏好正面、油金溢价回落；若破裂则相反",
        "time_horizon": "短期至中期",
    },
    {
        "id": "hormuz_closure_report",
        "keywords": ["关闭霍尔木兹海峡", "霍尔木兹海峡将对所有船只"],
        "event_type": "地缘冲突/航运",
        "summary": "有报道称伊朗军方宣布关闭霍尔木兹海峡。",
        "assets": ["原油", "LNG", "航运", "黄金"],
        "a_share_mapping": ["石油石化", "航运港口", "化工", "黄金"],
        "direction": "油运与避险溢价正面，全球权益风险偏好负面",
        "time_horizon": "短期",
    },
]


def _confidence(source: str, information_type: str) -> str:
    if information_type == "NOTICE":
        return "高"
    if source in {"新华社", "央视新闻", "中国政府网", "外交部", "路透社", "彭博"}:
        return "中高"
    if source in {"新浪网", "智通财经网", "市值风云"}:
        return "中低"
    return "低"


def extract_geopolitical_events(news_payload: dict) -> list[dict]:
    items = news_payload.get("data") if isinstance(news_payload, dict) else []
    if not isinstance(items, list):
        return []
    events = []
    for rule in EVENT_RULES:
        for item in items:
            text = f"{item.get('title', '')}\n{item.get('content', '')}"
            if not all(keyword in text for keyword in rule["keywords"][:1]):
                continue
            event = {k: v for k, v in rule.items() if k != "keywords"}
            event.update({
                "published_at": item.get("date"), "source": item.get("source") or "来源未标注",
                "source_url": item.get("jumpUrl"),
                "confidence": _confidence(str(item.get("source") or ""), str(item.get("informationType") or "")),
                "verification": "待官方或主流通讯社交叉验证；当前不得视作完全证实",
            })
            events.append(event)
            break
    return events


def extract_events_from_file(path: Path) -> list[dict]:
    return extract_geopolitical_events(json.loads(path.read_text(encoding="utf-8")))

