"""2026-12-25 user screenshots: delayed labels everywhere + focus byline junk."""

from src.briefing_cards import _preview_quote_line
from src.headline_clean import clean_headline_sentence
from src.taiwan_market_statistics import parse_twse_mi_index_turnover


def test_focus_strips_photo_credit_and_byline():
    raw = "圖／本報資料庫商傳媒｜林昭衡／綜合外電報導全球供應鏈重組帶動後端製造需求激增，馬來西亞半導體出口展現強勁動能"
    assert clean_headline_sentence(raw) == (
        "全球供應鏈重組帶動後端製造需求激增，馬來西亞半導體出口展現強勁動能"
    )


def test_focus_keeps_real_headline():
    raw = "台積電供應鏈重組帶動後端製造需求激增"
    assert clean_headline_sentence(raw) == raw
    assert clean_headline_sentence("記者會上台積電宣布擴產") == "記者會上台積電宣布擴產"


def _row(**overrides):
    row = {
        "ticker": "TAIEX", "price": 38040.02, "change_percent": 2.06,
        "freshness": "recent_close", "quote_delayed": True,
        "quote_date": "2026-12-24", "quote_time": "2026-12-24T13:30:00+08:00",
    }
    row.update(overrides)
    return row


def test_completed_close_is_not_labelled_delayed():
    line = _preview_quote_line(_row(), "TAIEX", "2026-12-24T14:20:00+08:00")
    assert line == "加權 38,040.02（+2.06%）"


def test_lagging_live_bar_labels_lag_minutes():
    row = _row(
        ticker="NQ", price=28152.0, change_percent=-0.21,
        freshness="live", session="premarket",
        quote_time="2026-12-24T20:45:00+08:00",
    )
    line = _preview_quote_line(row, "NQ", "2026-12-24T21:00:00+08:00")
    assert line == "那指期貨 28,152.00（-0.21%）（延遲約15分）"


def test_fresh_live_bar_has_no_delayed_label():
    row = _row(
        ticker="NQ", price=28152.0, change_percent=-0.21,
        freshness="live", session="premarket", quote_delayed=False,
        quote_time="2026-12-24T20:59:00+08:00",
    )
    line = _preview_quote_line(row, "NQ", "2026-12-24T21:00:00+08:00")
    assert "延遲" not in line


def test_mi_index_turnover_today():
    payload = {
        "date": "20261224", "stat": "OK",
        "tables": [{
            "title": "115年12月24日 大盤統計資訊",
            "fields": ["成交統計", "成交金額(元)", "成交股數(股)", "成交筆數"],
            "data": [
                ["1.一般股票", "543,784,363,980", "3,480,357,971", "2,301,708"],
                ["總計(1~15)", "588,294,518,817", "7,991,929,712", "2,868,682"],
            ],
        }],
    }
    turnover = parse_twse_mi_index_turnover(payload, target_date="2026-12-24")
    assert turnover["observed_date"] == "2026-12-24"
    assert turnover["trade_value"] == 588294518817
    assert parse_twse_mi_index_turnover(payload, target_date="2026-12-25") is None
