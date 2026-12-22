"""Focus line: one most-important one-sentence summary, all four slots.

2026-12-21 us_premarket screenshot: 今晚重點串了兩則新聞標題在一行.
Also app event section crowded markets into one line; render one per line.
"""
from pathlib import Path

from src.briefing_cards import _preview_event_titles, build_preview_message


def _preview_snapshot():
    def row(ticker):
        return {"ticker": ticker, "price": 100.0, "change": 1.0,
                "change_percent": 1.0, "quote_date": "2026-12-17",
                "freshness": "recent_close", "contract_month": "202701"}
    tickers = ["TAIEX", "TPEx", "TXF", "2330", "006208", "00685L", "DJIA",
               "S&P 500", "NASDAQ", "SOX", "ES", "NQ", "YM", "NVDA", "TSM",
               "USD/TWD", "US10Y"]
    return {"as_of": "2026-12-17T21:00:00+08:00",
            "indices": [row(t) for t in tickers], "quotes": [], "macro_quotes": [],
            "risk": {"us": {"vix": {"value": 22.75}, "sentiment": {"score": 23}}},
            "events": {"items": []},
            "taiwan_market_statistics": {"turnover": {"trade_value": 7377},
                "breadth": {"advancing": 841, "declining": 150},
                "institutional_flows": {"total_net": 129.5}}}

EVENTS = {"items": [
    {"title": "輝達只租不賣", "brief_summary": "輝達「只租不賣」改寫AI產業遊戲規則！分潤模式曝光，台灣供應鏈有何影響？",
     "importance": "normal"},
    {"title": "台積電缺料", "brief_summary": "台積電晶片設備供應鏈陷缺料困境，關鍵零組件高度仰賴日商",
     "importance": 9},
    {"title": "第三則", "brief_summary": "第三則不應出現", "importance": 1},
]}


def test_focus_is_single_most_important_sentence():
    titles = _preview_event_titles({"events": EVENTS})
    assert len(titles) == 1
    assert "台積電" in titles[0]  # importance 9 beats order
    assert "輝達" not in titles[0] and "第三則" not in titles[0]


def test_all_four_slots_one_focus_sentence():
    for slot in ("morning", "pre_open", "post_close", "us_premarket"):
        snapshot = _preview_snapshot()
        snapshot["events"] = EVENTS
        text, _gate = build_preview_message(snapshot, slot)
        focus = next(line for line in text.splitlines() if "焦點" in line or "重點" in line)
        assert "台積電" in focus, (slot, focus)
        assert "輝達" not in focus and "第三則" not in focus, (slot, focus)
        assert "；" not in focus.split("：", 1)[1], (slot, focus)


def test_app_renders_one_market_per_line():
    app = Path("site/app.js").read_text(encoding="utf-8")
    css = Path("site/styles.css").read_text(encoding="utf-8")
    assert "briefing-fact-line" in app and "marketLines" in app
    assert ".briefing-fact-line { display: block;" in css


def test_junk_packaging_title_never_focus():
    # 2026-12-22 pre_open screenshot: 今日焦點 was an editor packaging title.
    events = {"items": [
        {"title": "小編精選", "brief_summary": "小編今天（22日）精選5件國內外重要財經大事",
         "importance": 9},
        {"title": "台泥", "brief_summary": "台泥打入台積電供應鏈- 日報工商時報",
         "importance": 1},
    ]}
    titles = _preview_event_titles({"events": events})
    assert titles == ["台泥打入台積電供應鏈"]


def test_junk_variants_filtered_all_slots():
    for junk in ("台股懶人包一次看", "今日財經大事重點整理", "精選3則必看整理"):
        events = {"items": [
            {"brief_summary": junk, "importance": 9},
            {"brief_summary": "台積電擴大先進封裝產能【經濟日報】", "importance": 1},
        ]}
        for slot in ("morning", "pre_open", "post_close", "us_premarket"):
            snapshot = _preview_snapshot()
            snapshot["events"] = events
            text, _gate = build_preview_message(snapshot, slot)
            focus = next(line for line in text.splitlines() if "焦點" in line or "重點" in line)
            assert "台積電擴大先進封裝產能" in focus, (junk, slot, focus)
            assert junk not in focus and "經濟日報" not in focus, (junk, slot, focus)
