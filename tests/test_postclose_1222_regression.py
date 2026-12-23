"""2026-12-22 post-close regressions.

Payload shapes copied from the published 14:35 snapshot: the TAIEX card
carried today's MI_INDEX close while the brief text said
未取得可核對資料, statistics were still 12/21 but entered the summary
undated, and the news list kept a "- 日報 - 工商時報" tail.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")

TAIEX_TODAY = {
    "ticker": "TAIEX", "price": 38667.49, "previous_close": 39520.69,
    "change": -853.2, "change_percent": -2.16,
    "quote_date": "2026-12-22", "quote_time": "2026-12-22T13:30:00+08:00",
    "quote_basis": "TWSE_TAIEX_DAILY_CLOSE",
    "quote_source": "TWSE MI_INDEX official TAIEX close",
    "source_url": "https://www.twse.com.tw/exchangeReport/MI_INDEX?date=20261222&type=IND&response=json",
    "source_tier": "official", "freshness": "recent_close",
    "quote_delayed": True, "stale_used": False, "backup_used": False,
    "instrument_id": "twse:taiex",
}

STATS_YESTERDAY = {
    "status": "complete", "observed_date": "2026-12-21",
    "turnover": {"observed_date": "2026-12-21", "trade_value": 753652950258},
    "breadth": {
        "observed_date": "2026-12-21", "advancing": 868, "declining": 157,
        "scope_verified": True,
    },
    "institutional_flows": {"observed_date": "2026-12-21", "total_net": 64520678575},
}


def test_mi_index_taiex_close_qualifies_for_brief_text():
    from src.briefing_cards import _is_official_taiex_source_url, _quote_display_qualification

    assert _is_official_taiex_source_url(TAIEX_TODAY["source_url"])
    assert not _is_official_taiex_source_url(
        "https://www.twse.com.tw/exchangeReport/MI_INDEX?date=20261222&type=IND"
    )
    assert not _is_official_taiex_source_url("https://evil.example/MI_INDEX?date=20261222&type=IND&response=json")
    qualification = _quote_display_qualification(TAIEX_TODAY, "TAIEX")
    assert qualification["verified"] is True
    assert qualification["date"] == "2026-12-22"
    assert qualification["change_percent"] == -2.16


def test_summary_uses_today_quote_and_drops_stale_statistics_news_and_watch():
    from src.session_news import _quote_observations, _report_summary

    quotes = _quote_observations([TAIEX_TODAY], "taiwan", date(2026, 12, 22))
    assert quotes and quotes[0]["observed_date"] == "2026-12-22"
    summary = _report_summary(
        slot="post_close", market="taiwan", target_day=date(2026, 12, 22),
        story={"title": "台股重挫", "summary": "美眾院通過加強AI晶片出口管制法案，台股開低走低。"},
        story_day=date(2026, 12, 22), quote=None, quotes=quotes,
        snapshot={"taiwan_market_statistics": STATS_YESTERDAY},
    )
    text = summary["text"]
    assert "加權指數最近收盤下跌2.16%" in text
    assert "7,537" not in text and "645.2" not in text and "868" not in text
    assert "新聞輔助" not in text and "接下來看" not in text
    assert text.count("。") == 1


def test_summary_labels_non_today_quote():
    from src.session_news import _quote_observations

    txf_yesterday = {
        "ticker": "TXF", "price": 39873.0, "change": 1144.0,
        "change_percent": 2.95, "quote_date": "2026-12-21",
        "quote_time": "2026-12-21T13:45:00+08:00",
        "freshness": "recent_close", "contract_month": "202701",
        "quote_delayed": False, "stale_used": False,
    }
    quotes = _quote_observations([txf_yesterday], "taiwan", date(2026, 12, 22))
    if quotes:  # qualification may reject stale TXF entirely; never bare
        assert "非今日" in quotes[0]["text"]


def test_preview_statistics_units_and_date_label():
    from src.briefing_cards import build_preview_message

    snapshot = {
        "as_of": "2026-12-22T14:35:55+08:00",
        "indices": [TAIEX_TODAY],
        "quotes": [], "macro_quotes": [], "risk": {}, "events": {"items": []},
        "taiwan_market_statistics": STATS_YESTERDAY,
    }
    text, _gate = build_preview_message(snapshot, "post_close")
    assert "成交 7,537 億（12/21，非今日）" in text
    assert "三大法人合計 +645.2 億（12/21，非今日）" in text
    assert "753,652,950,258" not in text


def test_headline_tail_cleaning_all_surfaces():
    from src.event_alerts import _clean_title
    from src.headline_clean import clean_headline_sentence
    from src.macro_summary import build_macro_summary

    raw = "台泥打入台積電供應鏈- 日報 - 工商時報"
    assert clean_headline_sentence(raw) == "台泥打入台積電供應鏈"
    assert clean_headline_sentence("台泥打入台積電供應鏈- 日報 工商時報") == "台泥打入台積電供應鏈"
    assert _clean_title(raw) == "台泥打入台積電供應鏈"
    macro = build_macro_summary(
        {"is_major": True, "items": [{"short_label": "半導體／科技", "title": raw}]},
        {},
    )
    assert macro["items"][0]["text"] == "半導體／科技：台泥打入台積電供應鏈"


def test_txf_mis_selects_near_month_row():
    from src.taiwan_market_crosscheck import parse_taifex_txf

    payload = {"RtData": {"QuoteList": [
        {"SymbolID": "TXF-S", "CMonth": "202612", "CLastPrice": "39873",
         "CRefPrice": "38729", "CDate": "20261222", "CTime": "134500"},
        {"SymbolID": "TXF-S", "CMonth": "202701", "CLastPrice": "38600",
         "CRefPrice": "39873", "CDate": "20261222", "CTime": "134500"},
        {"SymbolID": "TXF-S", "CMonth": "202703", "CLastPrice": "38500",
         "CRefPrice": "39873", "CDate": "20261222", "CTime": "134500"},
    ]}}
    quote = parse_taifex_txf(payload, observed_on=date(2026, 12, 22))
    assert quote is not None
    assert quote["contract_month"] == "202701"
    assert quote["price"] == 38600.0
    assert quote["quote_date"] == "2026-12-22"


def test_source_check_never_waits_past_scheduled_send():
    from src.scheduled_preparation import preparation_window

    anchor = "2026-12-22T14:20:00+08:00"
    started = datetime(2026, 12, 22, 14, 5, tzinfo=TAIPEI).timestamp()
    window = preparation_window("post_close", anchor, started)
    assert datetime.fromtimestamp(window.source_check_deadline, TAIPEI).isoformat() == "2026-12-22T14:15:00+08:00"
