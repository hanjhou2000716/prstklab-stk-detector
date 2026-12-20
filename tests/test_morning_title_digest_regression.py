"""Screenshot regression (2026-12-20): duplicated 晨報 tail, generic 2-4 points."""

from src.market_digest import _theme_for_quotes
from src.telegram_client import canonical_short_message

GENERIC = (
    "價格資料提供目前市場狀態",
    "各市場若同向可作為價格確認",
    "持續核對費半、那斯達克、道瓊與台股主要指數是否延續",
)


def test_headline_trailing_slot_label_is_removed():
    # Exact screenshot headline shape.
    text = canonical_short_message(
        "晨報｜美股情緒40.4／中立／偏恐慌；台股現貨與台指期日盤休市；"
        "加權行情資料日 12/18；晨報",
        message_kind="scheduled_brief",
        label="晨報",
        limit=120,
    )
    assert text.endswith("12/18")
    assert text.count("晨報") == 1


def test_quote_theme_points_are_concrete_not_generic():
    theme = _theme_for_quotes([
        {"ticker": "S&P 500", "price": 7301.33, "change_percent": 1.46, "freshness": "recent_close"},
        {"ticker": "NASDAQ", "price": 24888.18, "change_percent": 1.92, "freshness": "recent_close"},
        {"ticker": "DJIA", "price": 49574.63, "change_percent": 1.23, "freshness": "recent_close"},
        {"ticker": "SOX", "price": 10194.41, "change_percent": 0.14, "freshness": "recent_close"},
    ])
    assert theme is not None
    joined = " ".join(
        str(theme[key]) for key in ("why_important", "market_implication", "stock_observation")
    )
    for generic in GENERIC:
        assert generic not in joined
    # Concrete facts from the day: breadth, average, strongest/weakest.
    assert "4漲0跌" in theme["why_important"]
    assert "+1.19%" in theme["why_important"]
    assert "同向收紅" in theme["market_implication"]
    assert "今日方向觀察" in theme["stock_observation"]
