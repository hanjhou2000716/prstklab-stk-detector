"""2026-12-26 screenshot: focus byline junk + stale night quote unlabelled."""

from src.briefing_cards import _preview_quote_line
from src.headline_clean import clean_headline_sentence


def test_focus_strips_name_place_byline():
    raw = (
        "商傳媒｜吳承岳／台北報導半導體大廠 AMD 執行長蘇姿丰預期"
        "公司 2027 年營收成長率將突破 80%"
    )
    assert clean_headline_sentence(raw) == (
        "半導體大廠 AMD 執行長蘇姿丰預期公司 2027 年營收成長率將突破 80%"
    )


def test_focus_keeps_real_headline_starting_with_reporter_word():
    assert clean_headline_sentence("記者會上台積電宣布擴產") == "記者會上台積電宣布擴產"


def _txf_row(**overrides):
    row = {
        "ticker": "TXF", "price": 38306.0, "change_percent": 2.52,
        "freshness": "recent_close", "quote_delayed": True,
        "quote_date": "2026-12-24", "quote_time": "2026-12-24T21:00:00+08:00",
    }
    row.update(overrides)
    return row


def test_two_day_old_quote_labels_its_date_not_delayed():
    line = _preview_quote_line(_txf_row(), "TXF", "2026-12-26T06:00:00+08:00")
    assert line == "台指期 38,306.00（+2.52%）（12/24，非今日）"
    assert "延遲" not in line


def test_one_day_old_quote_has_no_date_note():
    line = _preview_quote_line(_txf_row(), "TXF", "2026-12-25T06:00:00+08:00")
    assert line == "台指期 38,306.00（+2.52%）"


def test_same_day_live_quote_has_no_date_note():
    row = _txf_row(
        freshness="live", quote_delayed=False,
        quote_date="2026-12-26", quote_time="2026-12-26T05:59:00+08:00",
    )
    line = _preview_quote_line(row, "TXF", "2026-12-26T06:00:00+08:00")
    assert line == "台指期 38,306.00（+2.52%）"
