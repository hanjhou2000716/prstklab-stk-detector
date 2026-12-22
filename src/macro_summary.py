"""Create neutral macro summaries strictly from the current public snapshot."""
from __future__ import annotations

from typing import Any

from src.headline_clean import clean_headline_sentence


def build_macro_summary(
    events: dict[str, Any], risk: dict[str, Any], program: dict[str, Any] | None = None
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    if events.get("is_major"):
        for event in events.get("items", [])[:2]:
            title = clean_headline_sentence(str(event.get("title") or ""))
            if title:
                items.append({"label": "事件", "text": f"{event['short_label']}：{title}"})
    else:
        items.append({"label": "事件", "text": "今日無重大市場事件，持續觀察。"})
    for market in ("taiwan", "us"):
        item = risk.get(market, {})
        if market == "us" and item.get("sentiment"):
            text = f"美股情緒：{item['sentiment']['label']}"
        else:
            text = f"{item.get('label', '市場')}：{item.get('summary', '資料暫時無法取得')}"
        items.append({"label": "風險", "text": text})
    if program:
        items.append({
            "label": "節目更新",
            "text": program["title"],
            "url": program["url"],
            "source": program["source"],
            "published_at": str(program.get("published_at") or "") or None,
        })
    else:
        items.append({"label": "節目更新", "text": "最新公開節目暫時無法取得。"})
    return {
        "notice": "僅整理本次公開資料的已知事實與風險觀察；節目僅提供公開標題與原始連結，不替代完整內容。",
        "items": items[:5],
    }
