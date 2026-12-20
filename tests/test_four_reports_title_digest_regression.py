"""Four-report expansion of the 2026-12-20 morning fix.

Title tail dedupe and single update time are generic (#1296), but the
quote-theme implication/observation wording was morning-centric: Taiwan
slots carry only TAIEX/TXF and the US premarket slot carries premarket
moves, so those reports must not describe a US close -> Taiwan open.
"""

from src.market_digest import _theme_for_quotes
from src.telegram_client import canonical_short_message

GENERIC = (
    "價格資料提供目前市場狀態",
    "各市場若同向可作為價格確認",
    "持續核對費半、那斯達克、道瓊與台股主要指數是否延續",
)


def test_headline_trailing_slot_label_removed_for_each_report():
    for label in ("台股盤前", "台股盤後", "美股盤前"):
        text = canonical_short_message(
            f"{label}｜加權指數 38,437.38（+0.44%）；行情資料日 12/18；{label}",
            message_kind="scheduled_brief",
            label=label,
            limit=120,
        )
        assert text.count(label) == 1, text
        assert not text.endswith(label), text


def _taiwan_quotes():
    return [
        {"ticker": "TAIEX", "price": 38437.38, "change_percent": 0.44,
         "freshness": "recent_close", "quote_date": "2026-12-18"},
        {"ticker": "TXF", "price": 39571, "change_percent": 2.19,
         "freshness": "recent_close", "quote_date": "2026-12-18"},
    ]


def test_taiwan_slots_theme_describes_taiwan_not_us_close():
    for slot, phase in (("pre_open", "開盤前"), ("post_close", "收盤後")):
        theme = _theme_for_quotes(_taiwan_quotes(), slot)
        assert theme is not None
        joined = " ".join(
            str(theme[key])
            for key in ("why_important", "market_implication", "stock_observation")
        )
        for generic in GENERIC:
            assert generic not in joined
        assert "2漲0跌" in theme["why_important"]
        assert "加權與台指期" in theme["market_implication"]
        assert phase in theme["market_implication"]
        assert "美股主要指數同向收紅" not in joined
        assert "方向觀察" in theme["stock_observation"]


def test_us_premarket_theme_describes_premarket_not_close():
    theme = _theme_for_quotes([
        {"ticker": "S&P 500", "price": 7301.33, "change_percent": 0.31,
         "freshness": "live", "quote_date": "2026-12-18"},
        {"ticker": "NASDAQ", "price": 24888.18, "change_percent": 0.52,
         "freshness": "live", "quote_date": "2026-12-18"},
        {"ticker": "SOX", "price": 10194.41, "change_percent": -0.18,
         "freshness": "live", "quote_date": "2026-12-18"},
    ], "us_premarket")
    assert theme is not None
    joined = " ".join(
        str(theme[key])
        for key in ("why_important", "market_implication", "stock_observation")
    )
    for generic in GENERIC:
        assert generic not in joined
    assert "2漲1跌" in theme["why_important"]
    assert "美股盤前" in theme["market_implication"]
    assert "同向收紅" not in joined
    assert "今晚方向觀察" in theme["stock_observation"]
