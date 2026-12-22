from __future__ import annotations

from datetime import UTC, datetime

from src.session_news import build_session_news_summary


def _story(title: str, url: str, published_at: str, *, summary: str = "市場開盤焦點。", market: str = "us") -> dict:
    return {
        "title": title,
        "summary": summary,
        "canonical_url": url,
        "published_at": published_at,
        "market": market,
        "public_news_eligible": True,
        "event_cluster_key": url,
        "provider": "Reuters",
    }


def test_session_summary_selects_qualified_candidate_outside_top_five_and_binds_session():
    stories = [
        _story(f"Fed market rates update {index}", f"https://news.example/{index}",
               f"2024-01-04T21:{index:02d}:00+00:00", summary="聯準會公布利率決策，美股市場關注通膨。")
        for index in range(1, 8)
    ]
    payload = {
        "news": {"intelligence": {"us": {"stories": stories[:5], "editorial_candidates": stories}}},
    }
    result = build_session_news_summary(
        payload,
        "morning",
        datetime(2024, 1, 5, 2, 0, tzinfo=UTC),
        [{"ticker": "S&P 500", "price": 4800, "change_percent": 0.5, "freshness": "recent_close", "quote_date": "2024-01-04"}],
        market_scope_key=None,
    )
    assert result["status"] == "selected"
    assert result["story_id"] in {story["canonical_url"] for story in stories}
    assert result["target_session_date"] == "2024-01-04"
    assert len(result["summary_sentences"]) == 2
    assert len(result["summary"]) <= 140
    report_summary = result["report_summary"]
    assert report_summary["schema_version"] == "report-summary-v1"
    assert report_summary["status"] == "ready"
    assert len(report_summary["text"]) <= 420
    # Market facts are the one-sentence summary; the selected story
    # stays in the session-news fields, not appended as a news clause.
    assert "新聞輔助" not in report_summary["text"]
    assert "標普500最近收盤上漲0.50%" in report_summary["text"]
    # One-sentence focus summary (#1299), not a multi-sentence digest.
    assert len(report_summary["sentences"]) == 1
    assert report_summary["text"].count("。") == 1
    assert "價格參考" not in report_summary["text"]
    assert "不推論新聞因果" not in report_summary["text"]


def test_session_summary_rejects_future_undated_cross_market_and_ineligible_news():
    payload = {"news": {"intelligence": {"taiwan": {"editorial_candidates": [
        _story("台股開盤新聞", "https://news.example/future", "2024-01-03T01:00:00+00:00", market="taiwan"),
        _story("台股盤前新聞", "https://news.example/no-date", "", market="taiwan"),
        _story("美股開盤新聞", "https://news.example/us", "2024-01-03T00:00:00+00:00", market="us"),
        {**_story("促銷推薦", "https://news.example/ineligible", "2024-01-03T00:00:00+00:00", market="taiwan"), "public_news_eligible": False},
    ]}}}}
    result = build_session_news_summary(
        payload, "pre_open", datetime(2024, 1, 3, 0, 45, tzinfo=UTC), [],
        market_scope_key="taiwan",
    )
    assert result["status"] == "unavailable"
    assert result["source_url"] == ""
    assert "資料不足" in result["summary"]
    assert result["report_summary"]["status"] == "unavailable"
    assert result["report_summary"]["text"] == "目前沒有可核實的新聞或行情，總結暫未生成。"


def test_report_summary_excludes_quotes_rejected_by_shared_market_qualification():
    as_of = datetime(2024, 1, 5, 2, 0, tzinfo=UTC)
    rejected_quotes = [
        {
            "ticker": "S&P 500", "price": 4800, "change_percent": 0.5,
            "freshness": "recent_close", "quote_date": "2024-02-30",
            "quote_time": "2024-01-04T21:00:00+00:00",
        },
        {
            "ticker": "S&P 500", "price": 4800, "change_percent": 0.5,
            "freshness": "recent_close", "quote_date": "2024-01-04", "stale_used": True,
        },
        {
            "ticker": "S&P 500", "price": 4800, "change_percent": 0.5,
            "freshness": "recent_close", "quote_date": "2024-01-04", "quote_delayed": True,
        },
    ]
    for quote in rejected_quotes:
        result = build_session_news_summary(
            {"news": {"intelligence": {"us": {"editorial_candidates": []}}}},
            "morning", as_of, [quote], market_scope_key="us",
        )
        assert result["report_summary"]["status"] == "unavailable"
        assert result["report_summary"]["text"] == "目前沒有可核實的新聞或行情，總結暫未生成。"


def test_historical_session_story_is_explicit_and_quote_fallback_does_not_claim_news():
    historical = _story(
        "Market close wrap",
        "https://news.example/close",
        "2024-01-03T22:00:00+00:00",
        summary="美股市場收盤重點。",
        market="us",
    )
    result = build_session_news_summary(
        {"news": {"intelligence": {"us": {"editorial_candidates": [historical]}}}},
        "morning",
        datetime(2024, 1, 5, 2, 0, tzinfo=UTC),
        [{"ticker": "S&P 500", "price": 4800, "change_percent": -0.25, "freshness": "recent_close", "quote_date": "2024-01-03"}],
    )
    assert result["status"] == "recent_session_reference"
    assert "最近交易日參考" in result["reference_label"]
    assert "非本日" in result["reference_label"]
    # The stale quote is labelled non-today in the summary itself.
    assert "非今日" in result["report_summary"]["text"]
    assert "2024-01-03" not in result["report_summary"]["text"]

    fallback = build_session_news_summary(
        {"news": {"intelligence": {"us": {"editorial_candidates": []}}}},
        "morning",
        datetime(2024, 1, 5, 2, 0, tzinfo=UTC),
        [{"ticker": "S&P 500", "price": 4800, "change_percent": 0, "freshness": "recent_close", "quote_date": "2024-01-04"}],
    )
    assert fallback["status"] == "market_data_fallback"
    assert "新聞未取得" in fallback["headline"]
    assert len(fallback["summary_sentences"]) == 2
    assert fallback["report_summary"]["status"] == "ready"
    assert fallback["report_summary"]["text"].startswith("標普500最近收盤持平（0.00%）")
    assert len(fallback["report_summary"]["sentences"]) == 1


def test_session_summary_keeps_two_complete_sentences_within_140_characters():
    long_summary = "美股收盤聚焦與投資人觀察。" * 20
    result = build_session_news_summary(
        {"news": {"intelligence": {"us": {"editorial_candidates": [
            _story("美股收盤焦點", "https://news.example/long", "2024-01-04T21:00:00+00:00", summary=long_summary),
        ]}}}},
        "morning",
        datetime(2024, 1, 5, 2, 0, tzinfo=UTC),
        [{"ticker": "S&P 500", "price": 4800, "change_percent": 0.5, "freshness": "recent_close", "quote_date": "2024-01-04"}],
    )
    assert result["status"] == "selected"
    assert len(result["summary_sentences"]) == 2
    assert len(result["summary"]) <= 140
    assert result["summary_sentences"][0] == "美股收盤聚焦與投資人觀察。"
    assert "2024-01-04" not in result["summary_sentences"][1]
    assert "上漲0.50%" in result["summary_sentences"][1]
    assert len(result["report_summary"]["text"]) <= 420


def test_unrelated_gold_story_cannot_become_taiwan_market_focus_from_metadata_alone():
    gold = _story(
        "國際黃金價格創高，避險需求升溫",
        "https://news.example/gold",
        "2024-01-04T05:00:00+00:00",
        summary="黃金與美元走勢受到關注。",
        market="taiwan",
    )
    result = build_session_news_summary(
        {"news": {"intelligence": {"taiwan": {"editorial_candidates": [gold]}}}},
        "post_close",
        datetime(2024, 1, 4, 8, 0, tzinfo=UTC),
        [],
        market_scope_key="taiwan",
    )
    assert result["status"] == "unavailable"
    assert result["story_id"] == ""
    assert result["source_url"] == ""


def test_equity_focus_beats_higher_quality_but_unrelated_commodity_story():
    gold = _story(
        "Gold climbs as safe-haven demand rises",
        "https://news.example/gold-us",
        "2024-01-04T21:00:00+00:00",
        summary="Gold futures gain on safe-haven flows.",
        market="us",
    )
    stocks = _story(
        "美股收盤：主要指數收高",
        "https://news.example/us-stocks",
        "2024-01-04T21:01:00+00:00",
        summary="美股主要指數收高，市場等待企業財報。",
        market="us",
    )
    gold["source_tier"] = "official"
    result = build_session_news_summary(
        {"news": {"intelligence": {"us": {"editorial_candidates": [gold, stocks]}}}},
        "morning",
        datetime(2024, 1, 5, 2, 0, tzinfo=UTC),
        [{"ticker": "S&P 500", "price": 4800, "change_percent": 0.2, "freshness": "recent_close", "quote_date": "2024-01-04"}],
    )
    assert result["status"] == "selected"
    assert result["story_id"] == stocks["canonical_url"]


def test_taiwan_digest_is_market_summary_not_single_news():
    story = _story("友達光電在OTC US掛牌ADR", "https://news.example/auo",
                   "2024-01-04T00:30:00+00:00", summary="台股友達光電在OTC US掛牌ADR。", market="taiwan")
    payload = {"news": {"intelligence": {"taiwan": {"editorial_candidates": [story]}}},
               "taiwan_market_statistics": {
                   "turnover": {"trade_value": 737700000000},
                   "breadth": {"scope_verified": True, "advancing": 841, "declining": 150},
                   "institutional_flows": {"total_net": 12950000000}}}
    quotes = [
        {"ticker": "TAIEX", "price": 38267, "change_percent": 3.8, "freshness": "recent_close", "quote_date": "2024-01-04"},
        {"ticker": "TPEx", "price": 303.62, "change_percent": 4.37, "freshness": "recent_close", "quote_date": "2024-01-04"},
    ]
    result = build_session_news_summary(payload, "post_close", datetime(2024, 1, 4, 6, 20, tzinfo=UTC), quotes, market_scope_key="taiwan")
    text = result["report_summary"]["text"]
    assert text.startswith("加權指數")
    assert "櫃買指數" in text and "三大法人合計買超" in text
    # One-sentence summary: no generic watch tail, no news clause
    # once market facts lead (2026-12-22 post-close regression).
    assert "接下來看" not in text
    assert text.count("。") == 1
    assert "友達" not in text
    assert len(result["report_summary"]["sentences"]) == 1
    assert text.count("。") == 1
