from src.corporate_event_contract import normalize_corporate_event
from src.official_events import (
    MOPS_TERMS,
    SOURCES,
    TWSE_TERMS,
    _date_from_text,
    _headline_links,
    _is_recent_release,
    _mops_items,
    _rss_links,
    _twse_items,
    _twse_market_alert_items,
    _usgs_items,
    fetch_official_events,
)


def test_headline_links_are_deduplicated_and_resolved():
    links = _headline_links(
        '<a href="/x">CPI release</a><a href="/x">CPI release again</a>',
        "https://www.bls.gov/bls/newsrels.htm",
    )
    assert links == [("CPI release", "https://www.bls.gov/x", None)]


def test_official_event_fetch_keeps_only_material_release_titles(monkeypatch):
    class Response:
        text = '<rss><channel><item><title>Consumer Price Index released</title><link>https://www.bls.gov/release</link><pubDate>Fri, 24 Jul 2026 08:30:00 -0400</pubDate></item></channel></rss>'

        def raise_for_status(self):
            return None

    monkeypatch.setattr("src.official_events.requests.get", lambda *args, **kwargs: Response())
    monkeypatch.setattr("src.official_events._is_recent_release", lambda released_at: released_at is not None)
    monkeypatch.setattr("src.official_events._twse_items", lambda: [])
    monkeypatch.setattr("src.official_events._twse_market_alert_items", lambda: [])
    monkeypatch.setattr("src.official_events._mops_items", lambda: [])
    monkeypatch.setattr("src.official_events._sec_items", lambda: [])
    monkeypatch.setattr("src.official_events._usgs_items", lambda: [])

    snapshot = fetch_official_events()

    assert snapshot["items"]
    assert all(item["relevance"] == "official" for item in snapshot["items"])
    assert not snapshot["errors"]


def test_rss_parser_keeps_official_timestamp_and_link():
    rows = _rss_links(
        "<rss><channel><item><title>CPI released</title><link>https://example.com/cpi</link><pubDate>Fri, 24 Jul 2026 08:30:00 -0400</pubDate></item></channel></rss>",
        "https://example.com/feed.xml",
    )
    assert rows[0][0] == "CPI released"
    assert rows[0][1] == "https://example.com/cpi"
    assert rows[0][2].endswith("+00:00")


def test_html_date_parser_accepts_roc_and_gregorian_release_dates():
    assert _date_from_text("\u767c\u5e03\u65e5\u671f\uff1a115\u5e747\u670829\u65e5") == "2026-07-28T16:00:00+00:00"
    assert _date_from_text("2026/07/29 16:00") == "2026-07-28T16:00:00+00:00"


def test_future_dated_release_is_not_considered_fresh():
    assert _is_recent_release("2099-01-01T00:00:00+00:00") is False


def test_white_house_is_registered_as_a_first_party_security_source():
    source = next(item for item in SOURCES if item["key"] == "white-house")
    assert source["url"] == "https://www.whitehouse.gov/news/"
    assert "iran" in source["terms"]


def test_mops_daily_api_keeps_material_ordinary_share_announcement(monkeypatch):
    class Response:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"result": {"data": [["115/07/29", "10:05:30", "2330", "TSMC", MOPS_TERMS[0]]]}}

    monkeypatch.setattr("src.official_events.requests.post", lambda *args, **kwargs: Response())
    monkeypatch.setattr("src.official_events._is_recent_release", lambda released_at: released_at is not None)
    monkeypatch.setattr("src.official_events._taiwan_0050_codes", lambda: frozenset({"2330"}))

    items = _mops_items()

    assert items[0]["source_key"] == "mops"
    assert "2330" in items[0]["title"]
    assert items[0]["brief_summary"].startswith("0050｜2330")


def test_mops_consolidated_financial_report_is_observation_not_merger_alert(monkeypatch):
    class Response:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"result": {"data": [["115/10/28", "10:05:30", "2308", "Delta", "公告本公司115年第3季合併財務報告業經董事會通過"]]}}

    monkeypatch.setattr("src.official_events.requests.post", lambda *args, **kwargs: Response())
    monkeypatch.setattr("src.official_events._is_recent_release", lambda released_at: released_at is not None)
    monkeypatch.setattr("src.official_events._taiwan_0050_codes", lambda: frozenset({"2308"}))

    item = _mops_items()[0]

    assert item["corporate_routine"] is True
    assert item["corporate_alert_eligible"] is False
    assert item["notification_status"] == "observe_only"
    assert "例行財務報告" in item["brief_summary"]
    assert len(item["source_identity"]) > 20


def test_mops_non_0050_material_announcement_is_not_a_telegram_candidate(monkeypatch):
    class Response:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"result": {"data": [["115/07/29", "10:05:30", "8409", "Example", MOPS_TERMS[-1]]]}}

    monkeypatch.setattr("src.official_events.requests.post", lambda *args, **kwargs: Response())
    monkeypatch.setattr("src.official_events._is_recent_release", lambda released_at: released_at is not None)
    monkeypatch.setattr("src.official_events._taiwan_0050_codes", lambda: frozenset({"2330"}))
    assert _mops_items() == []


def test_twse_market_alert_keeps_recent_systemic_share_disposition(monkeypatch):
    class Response:
        @staticmethod
        def json():
            return [{"Date": "1150729", "Code": "2330", "Name": "TSMC", "ReasonsOfDisposition": "example"}]

    monkeypatch.setattr("src.official_events._request", lambda _: Response())
    monkeypatch.setattr("src.official_events._is_recent_release", lambda released_at: released_at is not None)

    items = _twse_market_alert_items()

    assert len(items) == 2
    assert all(item["source_key"] == "twse_market_alert" for item in items)


def test_twse_news_uses_roc_date_and_material_terms(monkeypatch):
    class Response:
        @staticmethod
        def json():
            return [{"Title": TWSE_TERMS[0], "Url": "https://twse.example/item", "Date": "1150729"}]

    monkeypatch.setattr("src.official_events._request", lambda _: Response())
    monkeypatch.setattr("src.official_events._is_recent_release", lambda released_at: released_at is not None)
    item = _twse_items()[0]
    assert item["source_key"] == "twse"
    assert item["released_at"].startswith("2026-07-29")


def test_usgs_major_quake_becomes_a_first_party_candidate(monkeypatch):
    class Response:
        @staticmethod
        def json():
            return {"features": [{"properties": {"mag": 7.1, "time": 1_785_000_000_000, "place": "Japan", "url": "https://usgs.example/event"}}]}

    monkeypatch.setattr("src.official_events._request", lambda _: Response())
    monkeypatch.setattr("src.official_events._is_recent_release", lambda released_at: released_at is not None)
    item = _usgs_items()[0]
    assert item["source_key"] == "usgs"
    # One message: what happened + Taiwan-market link + what to watch.
    assert "M7.1" in item["brief_summary"]
    assert "暫無台股直接影響" in item["brief_summary"]
    assert "觀察" in item["brief_summary"]
    assert item["region_key"] == "japan-kuril"
    assert item["magnitude"] == 7.1


def test_corporate_contract_marks_complete_mops_notice_eligible():
    item = normalize_corporate_event({
        "title": "2330 台積電：公告重大訊息",
        "url": "https://mops.twse.com.tw/example",
        "source_key": "mops",
        "relevance": "official",
        "released_at": "2026-08-05T01:00:00+00:00",
    }, fetched_at="2026-08-05T01:01:00+00:00")
    assert item["issuer_ticker"] == "2330"
    assert item["corporate_scope"] == "core_observation"
    assert item["corporate_candidate_eligible"] is True
    assert item["corporate_data_gaps"] == []


def test_corporate_contract_keeps_incomplete_sec_notice_visible_but_ineligible():
    item = normalize_corporate_event({
        "title": "SEC 8-K filing",
        "source_key": "sec",
        "relevance": "official",
        "released_at": "2026-08-05T01:00:00+00:00",
    }, fetched_at="2026-08-05T01:01:00+00:00")
    assert item["corporate_event"] is True
    assert item["corporate_candidate_eligible"] is False
    assert "missing_issuer" in item["corporate_data_gaps"]
