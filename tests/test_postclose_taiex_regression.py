"""2026-12-21 post-close regression: lagging official reports, stale values.

MI_INDEX/FMTQIK/MI_5MINS_HIST and the TAIFEX OpenAPI still showed the
2026-12-18 session at 20:00 on 2026-12-21, so the 14:20 report had no
TAIEX close and showed the 12/18 TXF close and statistics bare.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from src.briefing_cards import build_briefing_snapshot
from src.market_data import verified_same_day_close
from src.taiwan_market_statistics import parse_twse_mi_index_taiex, parse_twse_mis_taiex

MIS_PAYLOAD = {"msgArray": [{
    "c": "t00", "d": "20261221", "t": "13:33:00",
    "z": "39520.69", "y": "38437.38", "n": "發行量加權股價指數",
}]}


def test_mis_t00_same_day_close_after_1330():
    quote = parse_twse_mis_taiex(MIS_PAYLOAD, target_date="2026-12-21")
    assert quote is not None
    assert quote["price"] == 39520.69
    assert quote["change"] == 1083.31
    assert quote["change_percent"] == 2.82
    assert quote["quote_date"] == "2026-12-21"


def test_mis_t00_rejects_intraday_and_old_date_rows():
    intraday = {"msgArray": [{**MIS_PAYLOAD["msgArray"][0], "t": "11:00:00"}]}
    assert parse_twse_mis_taiex(intraday, target_date="2026-12-21") is None
    assert parse_twse_mis_taiex(MIS_PAYLOAD, target_date="2026-12-22") is None


def test_mis_quote_qualifies_as_verified_same_day_close():
    quote = parse_twse_mis_taiex(MIS_PAYLOAD, target_date="2026-12-21")
    assert quote is not None
    quote["source_attempts"] = [{
        "source": "twse_mis_t00", "outcome": "verified",
        "observed_date": "2026-12-21", "target_date": "2026-12-21",
    }]
    now = datetime(2026, 12, 21, 14, 25, tzinfo=ZoneInfo("Asia/Taipei"))
    assert verified_same_day_close(quote, "TAIEX", now=now) is quote


def test_mi_index_html_sign_cell_on_down_day():
    payload = {
        "stat": "OK", "date": "1151221", "tables": [{
            "title": "115年12月21日 價格指數(臺灣證券交易所)",
            "fields": ["指數", "收盤指數", "漲跌(+/-)", "漲跌點數", "漲跌百分比(%)"],
            "data": [["發行量加權股價指數", "38,000.00",
                      "<p style ='color:green'>-</p>", "437.38", "1.14"]],
        }],
    }
    quote = parse_twse_mi_index_taiex(payload, target_date="2026-12-21")
    assert quote is not None
    assert quote["change"] == -437.38
    assert quote["change_percent"] == -1.14


def test_post_close_old_txf_and_statistics_are_labelled_not_today():
    taiex = parse_twse_mis_taiex(MIS_PAYLOAD, target_date="2026-12-21")
    briefing = build_briefing_snapshot({
        "generated_at": "2026-12-21T14:40:00+08:00",
        "indices": [
            taiex,
            {"ticker": "TXF", "price": 38757, "change": 220, "change_percent": 0.57,
             "quote_date": "2026-12-18", "quote_time": "2026-12-18T13:45:00+08:00",
             "freshness": "recent_close", "contract_month": "202701",
             "contract_basis": "named_month_contract",
             "quote_basis": "TAIFEX_TXF_DAY|contract=202701|session=regular",
             "instrument_id": "market:txf:taifex:202701:regular", "session": "regular",
             "source_url": "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"},
        ],
        "quotes": [], "macro_quotes": [], "events": {"items": []},
        "taiwan_market_statistics": {
            "status": "complete", "observed_date": "2026-12-18",
            "turnover": {"observed_date": "2026-12-18", "trade_value": 1059704025774,
                         "unit": "元", "is_proxy": False,
                         "source_url": "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"},
            "breadth": {"observed_date": "2026-12-18", "advancing": 600, "declining": 411,
                        "unchanged": 69, "scope_verified": True, "is_proxy": False},
            "institutional_flows": {"observed_date": "2026-12-18", "total_net": 21470000000,
                                    "unit": "元", "is_proxy": False},
        },
    }, "post_close")
    sections = briefing["morning_analysis"]["sections"]
    pair_facts = sections[0]["facts"]
    assert "39,520.69" in pair_facts[0]
    assert "非今日" not in pair_facts[0]
    assert "38,757" in pair_facts[1]
    assert "2026-12-18，非今日" in pair_facts[1]
    assert all("2026-12-18，非今日" in fact for fact in sections[1]["facts"])
    # Stale values carry the date footer; same-day values must not.
    assert "2026-12-18" in sections[0]["date_footer"]
    assert "非今日" in sections[0]["date_footer"]


def test_taifex_mis_same_day_txf_quote_qualifies():
    from src.taifex_daily import _mis_txf_quote, qualify_txf_quote_for_display

    quote = _mis_txf_quote({
        "quote_date": "2026-12-21", "contract_month": "202701",
        "price": 39873, "change": 1144, "change_percent": 2.95,
    }, target_date="2026-12-21")
    assert quote is not None
    now = datetime(2026, 12, 21, 14, 25, tzinfo=ZoneInfo("Asia/Taipei"))
    result = qualify_txf_quote_for_display(quote, now=now)
    assert result["verified"] is True
    assert result["display_state"] == "recent_close"
    assert result["is_today"] is True
    assert _mis_txf_quote({
        "quote_date": "2026-12-18", "contract_month": "202701",
        "price": 38757, "change": 220, "change_percent": 0.57,
    }, target_date="2026-12-21") is None
