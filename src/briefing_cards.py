"""Build slot-aware, educational briefing cards from the public snapshot."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.briefing_narrative import NARRATIVE_VERSION, build_narrative
from src.headline_clean import clean_headline_sentence as _clean_focus_sentence
from src.headline_clean import is_junk_headline as _is_junk_focus
from src.market_scope import market_scope_for_slot, scope_snapshot

SLOT_TITLES = {
    "morning": "投資晨報儀表板",
    "pre_open": "台股盤前儀表板",
    "intraday": "台股盤中儀表板",
    "midday": "台股午盤儀表板",
    "afternoon": "台股收盤前儀表板",
    "post_close": "台股盤後儀表板",
    "us_premarket": "美股盤前儀表板",
    "us_open": "美股開盤儀表板",
}

# Legacy flat list retained for consumers that only need the principal
# benchmarks.  The Mini App uses ``market_topics`` below for the grouped
# layout and can add event-related instruments separately.
GLOBAL_TICKERS = ("TAIEX", "2330", "NIKKEI", "KOSPI", "NASDAQ", "SOX", "DJIA", "BRENT", "WTI", "GOLD", "BTC", "ETH")
SCOPED_TICKER_ORDER = {
    "taiwan": ("TAIEX", "TXF"),
    "us": ("S&P 500", "NASDAQ", "DJIA", "ES", "NQ", "YM", "SOX"),
}
_UNUSABLE_FRESHNESS = frozenset({"stale", "delayed", "unavailable", "unknown", "failed"})
_USABLE_FRESHNESS = frozenset({"live", "recent_close"})
_GENERIC_EVENT_CONTEXT = frozenset({
    "此公開事件可能影響市場預期",
    "可能連動主要股市、利率或商品市場",
    "觀察主要市場是否出現持續、同步且可核對的價格變化",
})
_MEDIA_CONTEXT_TAIL_RE = re.compile(
    r"\s*[-–—]\s*(?:Storm\.mg|Reuters|Bloomberg|Yahoo Finance|Yahoo股市|Yahoo新聞|Google News|CNBC|Financial Times|UDN|聯合新聞網|news\.cnyes\.com|鉅亨網|CMoney投資網誌|CMoney|財經焦點情報站)+\s*[。.!?]?\s*$",
    re.IGNORECASE,
)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _same_market_date(observed_date: str, as_of: Any, timezone_name: str) -> bool | None:
    """Return whether a verified quote belongs to the report's local calendar date."""
    try:
        reference = datetime.fromisoformat(str(as_of or "").replace("Z", "+00:00"))
        if reference.tzinfo is None or reference.utcoffset() is None:
            return None
        return observed_date == reference.astimezone(ZoneInfo(timezone_name)).date().isoformat()
    except (TypeError, ValueError):
        return None


_OFFICIAL_TAIEX_SOURCE_URLS = frozenset({
    "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK",
    "https://openapi.twse.com.tw/v1/indicesReport/MI_5MINS_HIST",
    "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw",
})
# The dated MI_INDEX after-trading report is the same official daily
# close (2026-12-22 it was the only same-day source: FMTQIK still
# showed 12/21).  An exact-match allowlist rejected it, so the card
# showed today's close while the brief text said 未取得可核對資料.
_OFFICIAL_TAIEX_MI_INDEX_RE = re.compile(
    r"https://www\.twse\.com\.tw/exchangeReport/MI_INDEX"
    r"\?date=\d{8}&type=(?:IND|ALLBUT0999)&response=(?:json|html)"
)


def _is_official_taiex_source_url(url: str) -> bool:
    return url in _OFFICIAL_TAIEX_SOURCE_URLS or bool(
        _OFFICIAL_TAIEX_MI_INDEX_RE.fullmatch(url)
    )


def _quote_display_qualification(
    quote: dict[str, Any] | None, ticker: str = "", *,
    allow_delayed_recent_close: bool = False,
) -> dict[str, Any]:
    """One conservative display decision shared by quote text and conclusions."""
    row = quote if isinstance(quote, dict) else {}
    raw_date = str(row.get("quote_date") or row.get("quote_time") or "").strip()
    observed_date = raw_date[:10]
    valid_date = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", observed_date))
    if valid_date:
        try:
            datetime.strptime(observed_date, "%Y-%m-%d")
        except ValueError:
            valid_date = False
    if not valid_date:
        observed_date = ""
    freshness = str(row.get("freshness") or row.get("data_status") or "").casefold()
    price = _finite_number(row.get("price"))
    change = _finite_number(row.get("change"))
    percent = _finite_number(row.get("change_percent"))
    contract_verified = (
        ticker != "TXF"
        or bool(re.fullmatch(r"\d{6}", str(row.get("contract_month") or "")))
    )
    official_taiex_identity = (
        ticker == "TAIEX"
        and row.get("source_tier") == "official"
        and row.get("quote_basis") == "TWSE_TAIEX_DAILY_CLOSE"
        and _is_official_taiex_source_url(str(row.get("source_url") or ""))
        and freshness == "recent_close"
    )
    official_taiex_close = (
        official_taiex_identity
        and row.get("stale_used") is not True
    )
    official_taiex_backup = (
        official_taiex_identity
        and row.get("backup_used") is True
        and row.get("official_fallback_used") is True
        and row.get("fallback_reason") == "verified_official_market_backup"
        and row.get("display_state") in {"recent_close", "historical_reference"}
        and row.get("alert_eligible") is False
    )
    verified = (
        price is not None
        and bool(observed_date)
        and freshness in _USABLE_FRESHNESS
        and (
            official_taiex_close
            or official_taiex_backup
            or (
                row.get("stale_used") is not True
                and (
                    row.get("quote_delayed") is not True
                    # A delayed bar that only claims recent_close is shown as
                    # a labelled close, never as live; rejecting it hid every
                    # US cash index in premarket (Yahoo bars are >10m old).
                    or (allow_delayed_recent_close and freshness == "recent_close")
                )
            )
        )
        and contract_verified
    )
    state = (
        str(row.get("display_state"))
        if official_taiex_backup else freshness
    )
    return {
        "verified": verified,
        "routine_eligible": verified,
        "alert_eligible": bool(
            verified and not official_taiex_backup and row.get("alert_eligible") is True
        ),
        "date": observed_date if verified else "",
        "freshness": freshness if verified else "unknown",
        "price": price if verified else None,
        "change": change if verified else None,
        "change_percent": percent if verified else None,
        "state": state if verified else "unavailable",
    }


def _format_compact_market_quote(
    name: str,
    price: float | None,
    point_change: float | None,
    percent_change: float | None,
) -> str:
    """Format one index or index-futures row without repeating group metadata."""
    if price is None:
        price_text = "行情未取得"
    else:
        price_text = f"{price:,.2f} 點"

    def signed(value: float | None, unit: str, missing: str) -> str:
        if value is None:
            return missing
        rounded = round(value, 2)
        if rounded == 0:
            return f"{0.0:,.2f}{unit}"
        return f"{rounded:+,.2f}{unit}"

    point_text = signed(point_change, " 點", "漲跌點數未提供")
    percent_text = signed(percent_change, "%", "漲跌幅未提供")
    if price is None:
        return f"{name}：{price_text}｜{point_text}（{percent_text}）"
    return f"{name} {price_text}｜{point_text}（{percent_text}）"


def _usable_change(item: dict[str, Any] | None) -> float | None:
    """Return a change only when its quote is usable for regime evidence."""
    if not item or item.get("change_percent") in (None, ""):
        return None
    freshness = str(item.get("freshness") or item.get("data_status") or "live").lower()
    if freshness in _UNUSABLE_FRESHNESS or item.get("quote_delayed") is True:
        return None
    try:
        value = float(item["change_percent"])
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _regime_factors(items: dict[str, dict[str, Any]], risk: dict[str, Any]) -> dict[str, float | int | None]:
    """Build conservative factor evidence from timestamped public quotes.

    Missing factors are intentionally omitted; ``classify_regime`` exposes the
    resulting gaps instead of treating a single index move as a full regime.
    """
    factors: dict[str, float | int | None] = {}
    equity_tickers = ("TAIEX", "NASDAQ", "SOX", "DJIA", "NIKKEI", "KOSPI")
    equity_moves = [move for ticker in equity_tickers if (move := _usable_change(items.get(ticker))) is not None]
    if equity_moves:
        factors["trend"] = round(max(-2.0, min(2.0, sum(equity_moves) / len(equity_moves) / 2)), 3)
    if len(equity_moves) >= 3:
        breadth = sum(1 if move > 0 else -1 if move < 0 else 0 for move in equity_moves)
        factors["breadth"] = round(max(-2.0, min(2.0, breadth / len(equity_moves) * 2)), 3)
    vix_changes: list[float] = []
    for value in risk.values() if isinstance(risk, dict) else ():
        vix = value.get("vix") if isinstance(value, dict) else None
        move = _usable_change(vix if isinstance(vix, dict) else None)
        if move is not None:
            vix_changes.append(move)
    if vix_changes:
        factors["volatility"] = round(max(-2.0, min(2.0, -sum(vix_changes) / len(vix_changes) / 5)), 3)
    for factor, ticker, sign, divisor in (
        ("rates", "US10Y", -1, 1), ("usd", "DXY", -1, 1),
        ("gold", "GOLD", -1, 2), ("oil", "WTI", -1, 2),
    ):
        move = _usable_change(items.get(ticker))
        if move is not None:
            factors[factor] = round(max(-2.0, min(2.0, sign * move / divisor)), 3)
    crypto = [move for ticker in ("BTC", "ETH") if (move := _usable_change(items.get(ticker))) is not None]
    if crypto:
        factors["crypto"] = round(max(-2.0, min(2.0, sum(crypto) / len(crypto) / 2)), 3)
    return factors


def _contagion_inputs(items: dict[str, dict[str, Any]], risk: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map the public snapshot into the cross-asset monitor contract."""
    equities = items.get("TAIEX") or items.get("NASDAQ") or {}
    vix_items: list[dict[str, Any]] = [
        value["vix"] for value in risk.values()
        if isinstance(value, dict) and isinstance(value.get("vix"), dict)
    ]
    vix: dict[str, Any] = next(
        (item for item in vix_items if _usable_change(item) is not None),
        vix_items[0] if vix_items else {},
    )
    usd = items.get("DXY") or {}
    return {"equities": equities, "vix": vix, "usd": usd}


def _move(item: dict[str, Any] | None) -> str:
    """Format a quote movement without treating a missing value as a signal."""
    if not item or item.get("change_percent") is None:
        return "資料暫時無法取得"
    return f"{float(item['change_percent']):+.2f}%"


def _price_move(item: dict[str, Any] | None, name: str) -> str:
    """Format the observed price and daily move for an evidence line."""
    if not item:
        return f"{name}資料暫時無法取得"
    price = _finite_number(item.get("price"))
    change = _usable_change(item)
    if price is None or change is None:
        return f"{name}資料暫時無法取得"
    currency = str(item.get("currency") or "").strip()
    suffix = f" {currency}" if currency and currency not in {"點", "TWD", "USD"} else (f" {currency}" if currency else "")
    return f"{name} {price:,.2f}{suffix}（{change:+.2f}%）"


def _source_note(*items: dict[str, Any] | None) -> str:
    """Return a compact provenance line for a report card."""
    notes: list[str] = []
    for item in items:
        if not item:
            continue
        label = str(item.get("source_label") or item.get("quote_source") or item.get("source_domain") or "").strip()
        observed = str(item.get("quote_time") or item.get("quote_date") or "").strip()
        if label or observed:
            if "T" in observed:
                observed = observed.replace("T", " ")[:16]
            notes.append(" | ".join(part for part in (label, observed) if part))
    unique = list(dict.fromkeys(notes))
    return "資料來源：" + "；".join(unique[:2]) if unique else ""


def _supporting_event_context(events: list[dict[str, Any]]) -> str:
    """Keep only specific context text for non-primary market cards."""
    for event in events:
        for key in ("market_context", "possible_linkage", "possible_impact"):
            value = str(event.get(key) or "").strip()
            if not value or any(marker in value for marker in _GENERIC_EVENT_CONTEXT):
                continue
            return _MEDIA_CONTEXT_TAIL_RE.sub("", value).strip()
    return ""


def _technical_line(item: dict[str, Any] | None, name: str) -> str:
    """Describe recent range location; never turn it into trade advice."""
    context = (item or {}).get("technical_context") or {}
    if context.get("status") != "ok":
        return f"{name}近20日區間資料不足，暫不判定支撐／壓力位置。"
    days = int(context.get("window_days") or 20)
    low = float(str(context.get("low")))
    high = float(str(context.get("high")))
    long_low = context.get("long_low")
    long_high = context.get("long_high")
    position = float(str(context.get("position_pct")))
    zone = context.get("zone") or "位於20日區間中段"
    as_of = str(context.get("as_of") or "").strip()
    long_range = ""
    if long_low is not None and long_high is not None:
        long_days = int(context.get("long_window_days") or 60)
        long_range = f"；近{long_days}日 {float(long_low):,.2f}–{float(long_high):,.2f}"
    as_of_text = f"，資料截至 {as_of}" if as_of else ""
    return f"{name}近{days}日區間 {low:,.2f}–{high:,.2f}{long_range}，目前{zone}（區間位置 {position:.0f}%）{as_of_text}。"


def _risk_line(risk: dict[str, Any] | None, market: str) -> str:
    """Format a public sentiment/VIX state without implying an action."""
    item = (risk or {}).get(market, {})
    sentiment = item.get("sentiment") or {}
    vix = item.get("vix") or {}
    sentiment_text = sentiment.get("label") or "資料暫時無法取得"
    score = sentiment.get("score")
    if score is not None:
        sentiment_text = f"{sentiment_text} {float(score):.1f}"
    vix_text = "VIX 資料暫時無法取得" if vix.get("value") is None else (
        f"VIX {float(vix['value']):.2f}" + (f"（{float(vix['change_percent']):+.2f}%）" if vix.get("change_percent") is not None else "")
    )
    return f"{sentiment_text}；{vix_text}。"


def _card(title: str, event: str, importance: str, market_impact: str, watch: str, *, source_note: str = "") -> dict[str, str]:
    card = {
        "title": title,
        "event": event,
        "importance": importance,
        "market_impact": market_impact,
        "watch": watch,
    }
    if source_note:
        card["source_note"] = source_note
    return card


def _direction(item: dict[str, Any] | None) -> str:
    """Return a neutral direction description only when a fresh change exists."""
    change = _finite_number((item or {}).get("change_percent"))
    if change is None:
        return "資料未完整"
    if change > 0:
        return "上漲"
    if change < 0:
        return "下跌"
    return "持平"


def _pair_relation(
    left: dict[str, Any] | None, right: dict[str, Any] | None, *, left_name: str, right_name: str,
) -> str:
    """Describe confirmation or divergence without claiming causality."""
    left_direction, right_direction = _direction(left), _direction(right)
    if "資料未完整" in {left_direction, right_direction}:
        return f"{left_name}或{right_name}資料未完整，暫不判定是否同步。"
    if left_direction == right_direction:
        return f"{left_name}與{right_name}同為{left_direction}，可作為同向價格確認。"
    if "持平" in {left_direction, right_direction}:
        return f"{left_name}與{right_name}未呈現一致方向，暫不視為同步訊號。"
    return f"{left_name}{left_direction}、{right_name}{right_direction}，呈現分歧，暫不推論跨市場因果。"


def _pair_observation(
    left: dict[str, Any] | None, right: dict[str, Any] | None, *, left_name: str, right_name: str,
) -> str:
    """Compare directions only for verified, same-date, same-freshness quotes."""
    left_row = left if isinstance(left, dict) else {}
    right_row = right if isinstance(right, dict) else {}
    left_ticker = str(left_row.get("ticker") or "")
    right_ticker = str(right_row.get("ticker") or "")
    left_display = _quote_display_qualification(left_row, left_ticker)
    right_display = _quote_display_qualification(right_row, right_ticker)
    left_move = left_display["change_percent"]
    right_move = right_display["change_percent"]
    if (
        not left_display["verified"] or not right_display["verified"]
        or left_display["date"] != right_display["date"]
        or left_display["freshness"] != right_display["freshness"]
        or left_move is None or right_move is None
    ):
        return "資料不足或口徑不同，暫不合併判讀。"
    if left_move * right_move < 0:
        return f"{left_name}與{right_name}方向不同，分別觀察。"
    if left_move == 0 or right_move == 0:
        return f"{left_name}或{right_name}持平，暫不視為同步訊號。"
    direction = "同漲" if left_move > 0 else "同跌"
    return f"{left_name}與{right_name}{direction}，可作為同日同口徑價格確認。"


def _statistics_observation(statistics: dict[str, Any]) -> str:
    """Describe verified Taiwan statistics without repeating index quotes."""
    parts: list[str] = []
    turnover = statistics.get("turnover")
    if isinstance(turnover, dict) and not isinstance(turnover.get("trade_value"), bool):
        value = _finite_number(turnover.get("trade_value"))
        if value is not None:
            unit = str(turnover.get("unit") or turnover.get("currency") or "").strip()
            parts.append(f"成交值 {value:,.2f}{unit}")
    breadth = statistics.get("breadth")
    if isinstance(breadth, dict) and breadth.get("scope_verified") is True:
        values = [_finite_number(breadth.get(key)) for key in ("advancing", "declining")]
        if all(value is not None for value in values):
            text = f"上漲 {values[0]:.0f} 家、下跌 {values[1]:.0f} 家"
            unchanged = _finite_number(breadth.get("unchanged"))
            if unchanged is not None:
                text += f"、平盤 {unchanged:.0f} 家"
            parts.append(text)
    flows = statistics.get("institutional_flows")
    if isinstance(flows, dict) and not isinstance(flows.get("total_net"), bool):
        value = _finite_number(flows.get("total_net"))
        if value is not None:
            unit = str(flows.get("unit") or flows.get("currency") or "").strip()
            parts.append(f"三大法人合計淨額 {value:+,.2f}{unit}")
    return "；".join(parts)


def _narrative_detail(narrative: dict[str, Any], label: str) -> str:
    """Read a generated detail for legacy card fields without rendering it twice."""
    details = narrative.get("details")
    if not isinstance(details, list):
        return ""
    for detail in details:
        if isinstance(detail, dict) and str(detail.get("label") or "").strip() == label:
            return str(detail.get("text") or "").strip()
    return ""


def _market_observations(
    items: dict[str, dict[str, Any]], risk: dict[str, Any] | None, events: list[dict[str, Any]],
    *, primary_theme: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Build the six fixed, detailed public-observation cards for every slot."""
    taiwan = items.get("TAIEX")
    tpex = items.get("TPEx")
    tsmc = items.get("2330")
    nasdaq = items.get("NASDAQ")
    sox = items.get("SOX")
    nikkei = items.get("NIKKEI")
    kospi = items.get("KOSPI")
    dxy = items.get("DXY")
    us10y = items.get("US10Y")
    usd_twd = items.get("USD/TWD")
    wti = items.get("WTI") or items.get("BRENT")
    gold = items.get("GOLD")
    btc = items.get("BTC")
    eth = items.get("ETH")
    if primary_theme is not None:
        # The digest is the single public decision source.  Do not let this
        # legacy card reach back into ``events[0]``: that bypass used to
        # reintroduce unqualified publisher tails and unrelated news after
        # the first-screen summary had correctly become quote-led.
        theme_title = str(primary_theme.get("title") or "").strip()
        is_quote_led = theme_title == "市場價格"
        primary_event = {
            "brief_title": "行情主導" if is_quote_led else theme_title,
            "summary": primary_theme.get("what_happened") if not is_quote_led else "",
            "why_important": primary_theme.get("why_important"),
            "market_context": primary_theme.get("market_implication"),
            "stock_observation": primary_theme.get("stock_observation"),
            "source_evidence": primary_theme.get("source_evidence") or [],
        }
        event_title = str(primary_event.get("brief_title") or "行情主導")
        event_text = str(primary_event.get("summary") or "")
        if is_quote_led:
            event_text = str(primary_theme.get("what_happened") or "本輪行情證據已載入。")
        event_market_context = str(primary_event.get("market_context") or "").strip()
        if is_quote_led:
            # A quote-led report may still use a specific, non-primary event
            # explanation in the semiconductor card.  It must never replace
            # the quote-led risk card or carry a raw headline/publisher tail.
            event_market_context = _supporting_event_context(events) or event_market_context
    else:
        primary_event = events[0] if events else {}
        event_title = str(primary_event.get("brief_title") or "今日無重大市場事件，持續觀察")
        event_text = str(primary_event.get("summary") or "本次未出現符合重大門檻的公開事件。")
        event_market_context = str(primary_event.get("market_context") or "").strip()

    return [
        _card(
            "台股總經",
            f"{_price_move(taiwan, '台指')}；{_price_move(tpex, '櫃買指數')}。台股風險：{_risk_line(risk, 'taiwan')}",
            "加權指數代表大型權值股，櫃買指數較反映中小型股；同步代表盤面廣度較一致，分歧則要保留產業結構差異。",
            _pair_relation(taiwan, tpex, left_name="加權指數", right_name="櫃買指數"),
            f"技術觀察：{_technical_line(taiwan, '加權指數')} {_technical_line(tpex, '櫃買指數')} 後續核對台指期是否與現貨收斂、成交量是否放大。",
            source_note=_source_note(taiwan, tpex),
        ),
        _card(
            "台積電／半導體",
            f"{_price_move(tsmc, '台積電')}；{_price_move(sox, '費半')}；{_price_move(nasdaq, 'Nasdaq')}。",
            "台積電、費半與 Nasdaq 同向時，較支持半導體／成長股風險偏好的共同變化；若只有單一市場變動，不足以推論產業趨勢。",
            f"{_pair_relation(sox, tsmc, left_name='費半', right_name='台積電')} {event_market_context}".strip(),
            f"技術觀察：{_technical_line(tsmc, '台積電')} {_technical_line(sox, '費半')} 後續核對台積電、AI 供應鏈財報展望與費半是否延續。",
            source_note=_source_note(tsmc, sox, nasdaq),
        ),
        _card(
            "科技產業",
            f"{_price_move(nasdaq, 'Nasdaq')}；{_price_move(sox, '費半')}；{_price_move(nikkei, '日經225')}；{_price_move(kospi, '韓國綜合')}。",
            "美日韓科技市場同向時，較能反映區域風險偏好；若分歧，可能由匯率、產業權重或本地政策造成，不直接視為全球趨勢。",
            _pair_relation(nasdaq, kospi, left_name="Nasdaq", right_name="韓國綜合"),
            f"技術觀察：{_technical_line(nasdaq, 'Nasdaq')} { _technical_line(kospi, '韓國綜合')} 後續觀察日韓下一交易時段與台股電子權值是否延續或分歧。",
            source_note=_source_note(nasdaq, nikkei, kospi),
        ),
        _card(
            "利率／匯率／黃金能源",
            f"{_price_move(dxy, '美元指數')}；{_price_move(us10y, '美國10年債殖利率')}；{_price_move(usd_twd, '美元兌台幣')}；{_price_move(gold, '黃金')}；{_price_move(wti, '油價')}。",
            "利率、美元、黃金與能源共同反映通膨及避險需求；只有同時觀察方向與資料時間，才能分辨利率重估或單一商品波動。",
            _pair_relation(dxy, gold, left_name="美元指數", right_name="黃金"),
            "技術觀察：核對美元與黃金是否同向、油價是否突破近20日區間，並觀察科技指數與台股權值是否同步或分歧。",
            source_note=_source_note(dxy, us10y, usd_twd, gold, wti),
        ),
        _card(
            "加密市場",
            f"{_price_move(btc, 'BTC')}；{_price_move(eth, 'ETH')}。",
            "BTC／ETH 是高波動風險偏好的補充觀察；需搭配 Nasdaq、美元與流動性資料，不把單一幣價變動當成股市方向。",
            _pair_relation(btc, eth, left_name="BTC", right_name="ETH"),
            f"技術觀察：{_technical_line(btc, 'BTC')} {_technical_line(eth, 'ETH')} 後續核對兩者是否同步、波動是否放大，以及科技股是否同向。",
            source_note=_source_note(btc, eth),
        ),
        _card(
            "風險提醒",
            f"本次焦點：{event_title}。{event_text} 美股風險：{_risk_line(risk, 'us')}",
            str(primary_event.get("why_important") or primary_event.get("trigger") or "目前以最新公開報價、官方資料與重大事件門檻持續核對。"),
            str(primary_event.get("market_context") or "沒有重大事件時，不將短期價格變動視為明確因果。"),
            str(primary_event.get("stock_observation") or "觀察主要市場、能源與利率是否出現同步且持續的價格變化。"),
            source_note=_source_note(primary_event),
        ),
    ]


def _quote_gap(item: dict[str, Any] | None, ticker: str, name: str) -> dict[str, Any]:
    """Describe an omitted quote without exposing a public placeholder line."""
    if not item:
        reason = "quote_missing"
        data_status = "unavailable"
    else:
        price = _finite_number(item.get("price"))
        change_raw = item.get("change_percent")
        if price is None:
            reason = "invalid_or_missing_price"
        elif change_raw in (None, ""):
            reason = "missing_change_percent"
        elif item.get("quote_delayed") is True:
            reason = "quote_delayed"
        elif str(item.get("freshness") or item.get("data_status") or "live").lower() in _UNUSABLE_FRESHNESS:
            reason = "quote_unusable_freshness"
        else:
            change = _finite_number(change_raw)
            reason = "invalid_or_missing_change_percent" if change is None else "quote_unavailable"
        data_status = str(item.get("data_status") or item.get("freshness") or "unavailable")
    return {
        "kind": "quote",
        "ticker": ticker,
        "name": name,
        "reason": reason,
        "data_status": data_status,
        "observed_at": (item or {}).get("quote_time") or (item or {}).get("quote_date"),
    }


def _morning_quote_evidence(item: dict[str, Any] | None, ticker: str, name: str) -> tuple[str | None, dict[str, Any] | None]:
    """Return one factual quote line and a bounded evidence projection."""
    if not item or _finite_number(item.get("price")) is None or _usable_change(item) is None:
        return None, None
    line = _price_move(item, name)
    evidence = {
        "ticker": item.get("ticker"),
        "name": item.get("name") or name,
        "price": item.get("price"),
        "change": item.get("change"),
        "change_percent": item.get("change_percent"),
        "currency": item.get("currency"),
        "freshness": item.get("freshness") or item.get("data_status"),
        "quote_date": item.get("quote_date") or item.get("quote_time"),
        "source": item.get("source_label") or item.get("quote_source") or item.get("source_domain"),
        "source_url": item.get("source_url"),
        "is_proxy": item.get("is_proxy"),
    }
    return line, {key: value for key, value in evidence.items() if value not in (None, "")}


def _morning_confidence(evidence_count: int, missing: bool = False) -> str:
    if evidence_count >= 2 and not missing:
        return "high"
    if evidence_count >= 1:
        return "medium"
    return "low"


def _briefing_summary_facts(
    digest: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build the compact, structured facts shown above the briefing cards."""
    assessment_value = digest.get("market_assessment")
    assessment: dict[str, Any] = assessment_value if isinstance(assessment_value, dict) else {}
    sections_value = assessment.get("summary_sections")
    sections: dict[str, Any] = sections_value if isinstance(sections_value, dict) else {}
    quote_evidence = [item for item in (digest.get("quote_evidence") or []) if isinstance(item, dict)]
    joint_value = assessment.get("joint_market_signal")
    joint: dict[str, Any] = joint_value if isinstance(joint_value, dict) else {}
    joint_evidence_value = joint.get("evidence")
    joint_evidence_groups = joint_evidence_value if isinstance(joint_evidence_value, dict) else {}
    joint_evidence = [
        item for rows in joint_evidence_groups.values() if isinstance(rows, list)
        for item in rows if isinstance(item, dict)
    ]
    scope = str(assessment.get("market_scope_key") or "")
    if scope in {"taiwan", "us"}:
        label = "台股市場狀態" if scope == "taiwan" else "美股市場狀態"
        value = str(sections.get("summary") or "資料不足，暫不判讀").strip()
        status_evidence = quote_evidence[:4]
    else:
        label = "台美市場狀態"
        value = str(joint.get("label") or "資料不足，台美狀態待確認").strip()
        status_evidence = joint_evidence[:4] or quote_evidence[:4]
    facts: list[dict[str, Any]] = [
        {
            "key": "market_status",
            "label": label,
            "value": value,
            "evidence_refs": status_evidence,
        },
    ]
    highlights = str(sections.get("market_highlights") or "").strip() or "本輪未取得可核對行情比較。"
    facts.append({
        "key": "quote_comparison",
        "label": "行情比較",
        "value": highlights,
        "evidence_refs": quote_evidence[:3],
    })
    return facts


def _morning_analysis(
    items: dict[str, dict[str, Any]],
    risk: dict[str, Any],
    assessment: dict[str, Any],
    themes: list[dict[str, Any]],
    as_of: Any,
    slot: str,
    taiwan_market_statistics: dict[str, Any] | None = None,
    markets: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the four evidence-driven morning sections.

    This is a projection of the existing quote, risk, event and digest data;
    unavailable quote factors are retained as structured system-analysis gaps,
    not public placeholder facts.
    """
    quote_specs = {
        "TAIEX": ("加權指數", "TAIEX"),
        "TPEx": ("櫃買指數", "TPEx"),
        "2330": ("台積電", "2330"),
        "SOX": ("費半", "SOX"),
        "NASDAQ": ("Nasdaq", "NASDAQ"),
        "NIKKEI": ("日經225", "NIKKEI"),
        "KOSPI": ("韓國綜合", "KOSPI"),
        "US10Y": ("美國10年債殖利率", "US10Y"),
        "DXY": ("美元指數", "DXY"),
        "USD/TWD": ("美元兌台幣", "USD/TWD"),
        "WTI": ("WTI油價", "WTI"),
        "BRENT": ("Brent油價", "BRENT"),
        "GOLD": ("黃金", "GOLD"),
    }

    def quote(ticker: str) -> tuple[str | None, dict[str, Any] | None]:
        name, _ = quote_specs[ticker]
        item = items.get(ticker)
        if ticker == "TPEx":
            item = item or items.get("TPEX")
        return _morning_quote_evidence(item, ticker, name)

    def structured_facts(
        facts: list[str], quote_facts: list[tuple[str, dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Keep quote direction structured so the UI never guesses by regex."""
        by_text = {text: evidence for text, evidence in quote_facts}
        return [
            {"text": text, **({"quote": by_text[text]} if text in by_text else {})}
            for text in facts
        ]

    def section(
        title: str,
        facts: list[str],
        why: str,
        transmission: str,
        observation: str,
        next_catalyst: str,
        evidence: list[dict[str, Any]],
        *,
        missing: bool = False,
        freshness: str = "本輪資料",
        quote_facts: list[tuple[str, dict[str, Any]]] | None = None,
        narrative: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "title": title,
            "facts": facts,
            "facts_structured": structured_facts(facts, quote_facts or []),
            "why_it_matters": why,
            "transmission": transmission,
            "market_observation": observation,
            "next_catalyst": next_catalyst,
            "evidence": evidence,
            "freshness": freshness,
            "confidence": _morning_confidence(len(evidence), missing),
        }
        if narrative is not None:
            # Additive contract: legacy consumers continue to receive the
            # original fields while new renderers use one shared narrative.
            result["narrative"] = narrative
            result["highlights"] = narrative.get("highlights", [])
            result["details"] = narrative.get("details", [])
            result["limitations"] = narrative.get("limitations", [])
        return result

    quote_gaps: list[dict[str, Any]] = []
    taiwan_lines: list[str] = []
    taiwan_quote_facts: list[tuple[str, dict[str, Any]]] = []
    taiwan_evidence: list[dict[str, Any]] = []
    for ticker in ("TAIEX", "TPEx"):
        line, evidence = quote(ticker)
        if evidence:
            assert line is not None
            taiwan_lines.append(line)
            taiwan_quote_facts.append((line, evidence))
            taiwan_evidence.append(evidence)
        else:
            name, _ = quote_specs[ticker]
            item = items.get(ticker)
            if ticker == "TPEx":
                item = item or items.get("TPEX")
            gap = _quote_gap(item, ticker, name)
            gap["checked_at"] = as_of
            quote_gaps.append(gap)
    taipei = None
    try:
        taipei = datetime.fromisoformat(str(as_of).replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Taipei"))
    except (TypeError, ValueError, OverflowError):
        pass
    taiwan_slots = {"morning", "pre_open", "intraday", "midday", "afternoon", "post_close"}
    taiwan_status = markets.get("taiwan") if isinstance(markets, dict) else None
    us_status = markets.get("us") if isinstance(markets, dict) else None
    taiwan_closed = isinstance(taiwan_status, dict) and taiwan_status.get("is_trading_day") is False
    us_closed = isinstance(us_status, dict) and us_status.get("is_trading_day") is False
    market_session_state = "本輪市場時段"
    if taipei is not None:
        if slot in taiwan_slots and (taipei.weekday() >= 5 or taiwan_closed):
            market_session_state = "台股休市，使用最近收盤資料"
        elif slot in taiwan_slots:
            market_session_state = "台股交易時段／最近收盤資料"
        elif slot in {"us_premarket", "us_open"} and us_closed:
            market_session_state = "美股休市，使用最近收盤資料"
        elif slot in {"us_premarket", "us_open"}:
            market_session_state = "美股交易時段／最近收盤資料"
    taiwan_facts = list(taiwan_lines)
    statistics = taiwan_market_statistics if isinstance(taiwan_market_statistics, dict) else {}
    statistics_missing: list[str] = []
    turnover = statistics.get("turnover") if isinstance(statistics.get("turnover"), dict) else None
    breadth = statistics.get("breadth") if isinstance(statistics.get("breadth"), dict) else None
    institution = statistics.get("institutional_flows") if isinstance(statistics.get("institutional_flows"), dict) else None
    if turnover and turnover.get("trade_value") is not None:
        taiwan_evidence.append({"kind": "turnover", **turnover})
    else:
        statistics_missing.append("成交值")
    if (
        breadth and breadth.get("scope_verified") is True
        and breadth.get("advancing") is not None and breadth.get("declining") is not None
    ):
        taiwan_evidence.append({"kind": "breadth", **breadth})
    else:
        statistics_missing.append(
            "市場廣度（統計範圍未確認）" if breadth else "市場廣度"
        )
    if institution and institution.get("total_net") is not None:
        taiwan_evidence.append({"kind": "institutional_flows", **institution})
    else:
        statistics_missing.append("三大法人")
    semiconductor_lines: list[str] = []
    semiconductor_quote_facts: list[tuple[str, dict[str, Any]]] = []
    semiconductor_evidence: list[dict[str, Any]] = []
    for ticker in ("2330", "SOX", "NASDAQ"):
        line, evidence = quote(ticker)
        if evidence:
            assert line is not None
            semiconductor_lines.append(line)
            semiconductor_quote_facts.append((line, evidence))
            semiconductor_evidence.append(evidence)
        else:
            name, _ = quote_specs[ticker]
            gap = _quote_gap(items.get(ticker), ticker, name)
            gap["checked_at"] = as_of
            quote_gaps.append(gap)
    primary_theme = themes[0] if themes and isinstance(themes[0], dict) else {}
    macro_lines: list[str] = []
    macro_quote_facts: list[tuple[str, dict[str, Any]]] = []
    macro_evidence: list[dict[str, Any]] = []
    for ticker in ("US10Y", "DXY", "USD/TWD"):
        line, evidence = quote(ticker)
        if evidence:
            assert line is not None
            macro_lines.append(line)
            macro_quote_facts.append((line, evidence))
            macro_evidence.append(evidence)
        else:
            name, _ = quote_specs[ticker]
            gap = _quote_gap(items.get(ticker), ticker, name)
            gap["checked_at"] = as_of
            quote_gaps.append(gap)
    commodity_lines: list[str] = []
    commodity_quote_facts: list[tuple[str, dict[str, Any]]] = []
    commodity_evidence: list[dict[str, Any]] = []
    for ticker in ("WTI", "BRENT", "GOLD"):
        line, evidence = quote(ticker)
        if evidence:
            assert line is not None
            commodity_lines.append(line)
            commodity_quote_facts.append((line, evidence))
            commodity_evidence.append(evidence)
        else:
            name, _ = quote_specs[ticker]
            gap = _quote_gap(items.get(ticker), ticker, name)
            gap["checked_at"] = as_of
            quote_gaps.append(gap)
    external_lines = [*macro_lines, *commodity_lines]
    external_evidence = [*macro_evidence, *commodity_evidence]

    confidence = str(assessment.get("confidence") or "low")
    market_highlights = str((assessment.get("summary_sections") or {}).get("market_highlights") or "").strip()
    dominant_driver = str(assessment.get("dominant_driver") or "市場主因仍待價格確認")
    joint_value = assessment.get("joint_market_signal")
    joint: dict[str, Any] = joint_value if isinstance(joint_value, dict) else {}
    joint_label = str(joint.get("label") or "資料不足，台美狀態待確認").strip()
    event_evidence = [
        item for item in (primary_theme.get("source_evidence") or primary_theme.get("evidence") or [])
        if isinstance(item, dict)
    ][:3]
    risk_facts = [joint_label, market_highlights or "本輪未取得可核對行情比較。"]
    all_risk_evidence = [*event_evidence, *semiconductor_evidence[:1], *taiwan_evidence[:1]]
    gap_names = {
        str(gap.get("ticker")): str(gap.get("name") or gap.get("ticker") or "資料")
        for gap in quote_gaps
    }
    narratives = {
        "risk": build_narrative(
            slot=slot,
            section="risk",
            as_of=as_of,
            facts=risk_facts,
            quote_evidence=[*semiconductor_evidence[:1], *taiwan_evidence[:1], *macro_evidence[:1]],
            themes=themes,
            assessment=assessment,
            limitations=[gap_names[key] for key in gap_names],
        ),
        "taiwan": build_narrative(
            slot=slot,
            section="taiwan",
            as_of=as_of,
            facts=taiwan_lines,
            quote_evidence=taiwan_evidence,
            themes=themes,
            assessment=assessment,
            statistics=statistics,
            limitations=[*statistics_missing, *[gap_names[key] for key in ("TAIEX", "TPEx") if key in gap_names]],
        ),
        "semiconductor": build_narrative(
            slot=slot,
            section="semiconductor",
            as_of=as_of,
            facts=semiconductor_lines,
            quote_evidence=semiconductor_evidence,
            themes=themes,
            assessment=assessment,
            limitations=[gap_names[key] for key in ("2330", "SOX", "NASDAQ") if key in gap_names],
        ),
        "external": build_narrative(
            slot=slot,
            section="external",
            as_of=as_of,
            facts=external_lines,
            quote_evidence=external_evidence,
            themes=themes,
            assessment=assessment,
            limitations=[gap_names[key] for key in ("US10Y", "DXY", "USD/TWD", "WTI", "BRENT", "GOLD") if key in gap_names],
        ),
    }
    risk_observation = ""
    if all_risk_evidence:
        if "分歧" in joint_label or assessment.get("conflict_flags"):
            risk_observation = "台美價格方向分歧，暫不推論跨市場因果。"
        elif len(all_risk_evidence) >= 2:
            risk_observation = "台美價格方向可作為初步確認，等待事件與下一個同口徑收盤。"
        else:
            risk_observation = "目前只有部分價格證據，等待另一個獨立面向確認。"
    taiwan_observation = "；".join(
        value for value in (
            _pair_observation(
                items.get("TAIEX"),
                items.get("TPEx") or items.get("TPEX"),
                left_name="加權指數",
                right_name="櫃買指數",
            ),
            _statistics_observation(statistics),
        ) if value
    )
    semiconductor_observation = _pair_observation(
        items.get("SOX"), items.get("2330"), left_name="費半", right_name="台積電",
    ) or _pair_observation(
        items.get("NASDAQ"), items.get("SOX"), left_name="Nasdaq", right_name="費半",
    )
    external_observation = _pair_observation(
        items.get("DXY"), items.get("GOLD"), left_name="美元指數", right_name="黃金",
    ) or _pair_observation(
        items.get("US10Y"), items.get("USD/TWD"), left_name="美國10年債殖利率", right_name="美元兌台幣",
    )
    risk_why = _narrative_detail(narratives["risk"], "為何重要") or "新聞只用於說明關注主因；市場方向仍須由至少兩個獨立價格面向核對。"
    risk_transmission = _narrative_detail(narratives["risk"], "可能傳導") or f"{dominant_driver}；行情與事件若未同步，維持待確認，不推論因果。"
    risk_next = _narrative_detail(narratives["risk"], "下一項催化劑") or "等待下一個同口徑收盤或官方資料核對。"
    taiwan_why = _narrative_detail(narratives["taiwan"], "為何重要") or "加權與櫃買可分辨權值股與中小型股是否同向。"
    taiwan_transmission = _narrative_detail(narratives["taiwan"], "可能傳導") or "台股盤面需與美元兌台幣及外圍科技股交叉觀察。"
    taiwan_next = "等待下一次可核對的官方成交、廣度與法人資料。" if statistics_missing else (
        _narrative_detail(narratives["taiwan"], "下一項催化劑") or "等待下一次同口徑台股盤面資料核對。"
    )
    semiconductor_why = _narrative_detail(narratives["semiconductor"], "為何重要") or "台積電、費半與 Nasdaq 的相對方向可交叉確認科技風險偏好。"
    semiconductor_transmission = _narrative_detail(narratives["semiconductor"], "可能傳導") or "方向不一致時保留分歧，題材不能取代價格確認。"
    semiconductor_next = _narrative_detail(narratives["semiconductor"], "下一項催化劑") or "等待下一次科技股收盤或公司公告核對。"
    external_why = _narrative_detail(narratives["external"], "為何重要") or "利率、美元、能源與黃金提供估值、通膨及避險背景。"
    external_transmission = _narrative_detail(narratives["external"], "可能傳導") or "只有在價格與資料時間一致時，才形成外部風險傳導觀察。"
    external_next = _narrative_detail(narratives["external"], "下一項催化劑") or "等待下一次可核對的總經或政策資料。"
    sections = [
        section(
            "今日風險判讀",
            risk_facts,
            risk_why,
            risk_transmission,
            risk_observation,
            risk_next,
            all_risk_evidence,
            missing=len(all_risk_evidence) < 2,
            quote_facts=semiconductor_quote_facts[:1] + macro_quote_facts[:1],
            narrative=narratives["risk"],
        ),
        section(
            "台股總經與盤面",
            taiwan_facts,
            taiwan_why,
            taiwan_transmission,
            taiwan_observation,
            taiwan_next,
            taiwan_evidence,
            missing=bool(statistics_missing) or len(taiwan_evidence) < 2,
            quote_facts=taiwan_quote_facts,
            narrative=narratives["taiwan"],
        ),
        section(
            "台積電／半導體與 AI",
            semiconductor_lines,
            semiconductor_why,
            semiconductor_transmission,
            semiconductor_observation,
            semiconductor_next,
            semiconductor_evidence,
            missing=len(semiconductor_evidence) < 2,
            quote_facts=semiconductor_quote_facts,
            narrative=narratives["semiconductor"],
        ),
        section(
            "利率、匯率與外部風險",
            external_lines,
            external_why,
            external_transmission,
            external_observation,
            external_next,
            external_evidence,
            missing=len(external_evidence) < 2,
            quote_facts=macro_quote_facts + commodity_quote_facts,
            narrative=narratives["external"],
        ),
    ]
    return {
        "ruleset": "morning_analysis_evidence_v4",
        "narrative_version": NARRATIVE_VERSION,
        "evidence_as_of": as_of,
        # Kept as an additive field for old readers, but blank for current
        # releases so the UI cannot render a meaningless meta strip.  Real
        # closed-market information remains a fact in the Taiwan section.
        "market_session_state": "",
        "overall_stance": assessment.get("stance") or "divergent",
        "confidence": confidence,
        "sections": sections,
        "missing_evidence": [
            *dict.fromkeys(statistics_missing),
            *[gap["name"] for gap in quote_gaps],
            "下一項已知總經或政策催化劑",
        ],
        "system_analysis": {
            "data_gaps": [
                {"kind": "statistics", "name": name, "reason": "not_available_this_round", "checked_at": as_of}
                for name in dict.fromkeys(statistics_missing)
            ] + list({
                str(gap.get("ticker")): gap for gap in quote_gaps
            }.values()),
            "note": "公開卡片只呈現已核對事實；資料缺口保留於系統分析資料。",
            "market_session_state": market_session_state if "休市" in market_session_state else None,
            "joint_market_signal": {
                "status": joint.get("status"),
                "label": joint_label,
                "confidence": joint.get("confidence"),
                "valid_factor_count": joint.get("valid_factor_count"),
                "risk_adjustments": joint.get("risk_adjustments", []),
                "excluded_factors": joint.get("excluded_factors", []),
                "evidence": joint.get("evidence", {}),
            },
        },
        "source_health_notes": [
            "本分析只使用本輪已載入的公開行情、風險與合格事件。",
            "缺少的資料不以固定模板或推測補足。",
        ],
    }


def _placeholder(ticker: str, name: str, currency: str = "") -> dict[str, Any]:
    """Keep a fixed topic card visible when a public quote is unavailable."""
    return {"ticker": ticker, "name": name, "currency": currency, "price": None, "change_percent": None,
            "quote_basis": "公開資料暫時無法取得", "data_status": "unavailable"}


def _topic_quote(items: dict[str, dict[str, Any]], ticker: str, name: str, currency: str = "點") -> dict[str, Any]:
    return items.get(ticker) or _placeholder(ticker, name, currency)


def _market_topics(items: dict[str, dict[str, Any]], events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build fixed market themes plus event-driven extras."""
    events = events if isinstance(events, list) else []
    taiwan = _topic_quote(items, "TAIEX", "台股加權", "點")
    txf = _topic_quote(items, "TXF", "台指期", "點")
    ai_second = items.get("NVDA") or _topic_quote(items, "SOX", "半導體（費半）", "點")
    topics = [
        {"title": "臺灣總經", "items": [taiwan, txf]},
        {"title": "AI科技業", "items": [_topic_quote(items, "2330", "台積電", "TWD"), ai_second]},
        {"title": "亞洲相關", "items": [_topic_quote(items, "NIKKEI", "日經225", "點"), _topic_quote(items, "KOSPI", "韓國綜合", "點")]},
        {"title": "美股相關", "items": [_topic_quote(items, "NASDAQ", "Nasdaq", "點"), _topic_quote(items, "SOX", "費半", "點"), _topic_quote(items, "DJIA", "道瓊", "點")]},
    ]
    fixed = {
        str(item.get("ticker"))
        for topic in topics
        for item in topic["items"]
        if isinstance(item, dict)
    }
    event_text = " ".join(str(event.get(key) or "") for event in events for key in ("event_type", "short_label", "brief_title", "title" )).lower()
    dynamic_tickers: tuple[str, ...]
    dynamic_tickers = ("BTC", "ETH") if any(term in event_text for term in ("crypto", "加密", "btc", "eth")) else ()
    if any(term in event_text for term in ("oil", "energy", "能源", "原油", "gold", "黃金", "地緣")):
        dynamic_tickers += ("WTI", "BRENT", "GOLD")
    if any(term in event_text for term in ("fed", "利率", "通膨", "貨幣", "policy", "重大經濟")):
        dynamic_tickers += ("DXY", "US10Y", "USD/TWD")
    dynamic = []
    for ticker in dict.fromkeys(dynamic_tickers):
        if ticker in fixed or ticker not in items:
            continue
        dynamic.append(items[ticker] | {"topic": "事件相關"})
    return topics, dynamic


def _is_verified_premarket_quote(quote: dict[str, Any], as_of: Any) -> bool:
    """Bounded delayed-premarket qualification shared by display and gate.

    CME quotes on Yahoo are exchange-delayed ~10-15 minutes. The display
    layer accepted them inside a 60-minute window, but the quality gate
    counted the same rows missing (generic qualification rejects delayed
    bars), so a fully displayed us_premarket could still fail closed
    (2026-12-23 21:00 report never sent).
    """
    if (
        str(quote.get("freshness") or quote.get("data_status") or "").casefold()
        not in {"live", "recent_close"}
        or quote.get("stale_used") is True
        or str(quote.get("session") or "").casefold().replace("-", "_").replace(" ", "_")
        not in {"premarket", "pre_market", "pre"}
        or _finite_number(quote.get("price")) is None
        or _finite_number(quote.get("change_percent")) is None
        or not str(quote.get("quote_source") or quote.get("source_label") or quote.get("source") or "").strip()
    ):
        return False
    contract_basis = str(quote.get("contract_basis") or "").casefold()
    contract_month = str(quote.get("contract_month") or "")
    if contract_basis != "continuous_contract" and not re.fullmatch(r"\d{6}", contract_month):
        return False
    try:
        observed = datetime.fromisoformat(str(quote.get("quote_time") or "").replace("Z", "+00:00"))
        snapshot_time = datetime.fromisoformat(str(as_of).replace("Z", "+00:00"))
        if observed.tzinfo is None or snapshot_time.tzinfo is None:
            return False
        new_york = ZoneInfo("America/New_York")
        observed_et = observed.astimezone(new_york)
        snapshot_day = snapshot_time.astimezone(new_york).date()
    except (TypeError, ValueError, OverflowError):
        return False
    if not (
        observed_et.date() == snapshot_day
        and (4 <= observed_et.hour < 9 or (observed_et.hour == 9 and observed_et.minute < 30))
    ):
        return False
    if quote.get("quote_delayed") is True:
        return timedelta(0) <= snapshot_time - observed <= timedelta(minutes=60)
    return True


def _scoped_quote_qualification(
    quote: dict[str, Any] | None, ticker: str, as_of: Any,
) -> dict[str, Any]:
    if ticker != "TXF":
        return _quote_display_qualification(quote, ticker)
    try:
        reference_time = datetime.fromisoformat(str(as_of or "").replace("Z", "+00:00"))
        if reference_time.tzinfo is None or reference_time.utcoffset() is None:
            return {"verified": False, "date": "", "freshness": "unknown", "price": None,
                    "change": None, "change_percent": None, "state": "unavailable"}
    except ValueError:
        return {"verified": False, "date": "", "freshness": "unknown", "price": None,
                "change": None, "change_percent": None, "state": "unavailable"}
    from src.taifex_daily import qualify_txf_quote_for_display

    result = qualify_txf_quote_for_display(quote, now=reference_time)
    return {
        "verified": bool(result.get("verified")),
        "routine_eligible": bool(result.get("verified")),
        "alert_eligible": result.get("alert_eligible") is True,
        "date": str(result.get("date") or ""),
        "is_today": result.get("is_today") is True,
        "freshness": str(result.get("freshness") or "unknown"),
        "price": result.get("price"),
        "change": result.get("change"),
        "change_percent": result.get("change_percent"),
        "state": str(result.get("display_state") or "unavailable"),
        "qualification_reason": str(result.get("reason") or ""),
    }


def _scoped_quote_detail(
    item: dict[str, Any] | None, ticker: str, name: str, *, scope: str, as_of: Any = None,
) -> tuple[str, dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    row = item if isinstance(item, dict) else {}
    if ticker in {"S&P 500", "NASDAQ", "DJIA", "SOX"}:
        # Same delayed-recent-close allowance the US display sections use;
        # without it the quality gate counted displayed cash indices missing.
        qualification = _quote_display_qualification(
            row, ticker, allow_delayed_recent_close=True,
        )
    elif ticker in {"ES", "NQ", "YM"} and _is_verified_premarket_quote(row, as_of):
        qualification = {
            "verified": True, "routine_eligible": True, "alert_eligible": False,
            "date": str(row.get("quote_time") or "")[:10],
            "freshness": str(row.get("freshness") or "live").casefold(),
            "price": _finite_number(row.get("price")),
            "change": _finite_number(row.get("change")),
            "change_percent": _finite_number(row.get("change_percent")),
            "state": "verified_premarket",
        }
    else:
        qualification = _scoped_quote_qualification(row, ticker, as_of)
    price = qualification["price"]
    change = qualification["change_percent"]
    point_change = qualification["change"]
    observed = str(row.get("quote_time") or row.get("quote_date") or "").strip()
    freshness = str(qualification.get("state") or qualification["freshness"])
    missing_reason = "quote_missing" if not row else "quote_unusable_or_time_unverified"
    if ticker == "TXF" and row and not re.fullmatch(r"\d{6}", str(row.get("contract_month") or "")):
        missing_reason = "official_contract_month_unverified"
    if not qualification["verified"]:
        evidence = {
            key: row.get(key)
            for key in (
                "ticker", "name", "price", "change", "change_percent", "currency",
                "freshness", "data_status", "quote_date", "quote_time", "source_tier", "source_label",
                "quote_source", "source", "source_url", "crosscheck_sources", "contract_month", "contract_basis",
                "session", "quote_delayed", "stale_used", "quote_basis", "instrument_id", "backup_used",
                "official_fallback_used", "source_attempts",
            )
            if row.get(key) not in (None, "")
        }
        return f"{name}資料未取得或口徑未核實", evidence, {
            "ticker": ticker, "name": name, "reason": missing_reason,
        }, qualification
    basis = str(row.get("quote_basis") or "").strip()
    contract_note = ""
    if ticker == "TXF":
        contract_note = f"，契約月份 {row['contract_month']}，日盤"
    elif ticker in {"ES", "NQ", "YM"}:
        contract_basis = str(row.get("contract_basis") or "continuous_contract")
        contract_note = "，連續合約，未標示特定到期月" if contract_basis == "continuous_contract" else f"，{contract_basis}"
    date_matches = observed[:10] == qualification["date"]
    date_note = observed.replace("T", " ")[:19] if date_matches else str(qualification["date"])
    point_note = f"漲跌 {point_change:+,.2f} 點；" if point_change is not None else "漲跌點數未提供；"
    percent_note = f"{change:+.2f}%" if change is not None else "漲跌幅未提供"
    freshness_label = {
        "live": "盤中行情",
        "recent_close": "最近收盤",
        "historical_reference": "最近已核實歷史參考，非今日／非即時",
    }.get(freshness, "時間口徑待核實")
    quote_label = f"{name}{contract_note} 行情 {price:,.2f}；{point_note}{percent_note}；觀測 {date_note}；{freshness_label}"
    if basis:
        quote_label += f"；{basis}"
    evidence = {
        key: row.get(key)
        for key in (
            "ticker", "name", "price", "change", "change_percent", "quote_date", "quote_time",
            "freshness", "display_state", "data_status", "quote_basis", "instrument_id", "quote_source", "source_label",
            "source_url", "source_tier", "crosscheck_sources", "alert_eligible", "routine_eligible",
            "session", "contract_month", "contract_basis", "quote_delayed",
            "stale_used", "backup_used", "official_fallback_used", "source_attempts",
        )
        if row.get(key) not in (None, "")
    }
    return quote_label, evidence, None, qualification


def _scoped_morning_analysis(
    items: dict[str, dict[str, Any]], scope: str, as_of: Any, slot: str,
    taiwan_market_statistics: dict[str, Any] | None = None,
    *, release_id: str = "", snapshot_id: str = "",
    market_sentiments: list[dict[str, Any]] | None = None,
    source_errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build only the market-specific explanations required for these slots."""
    specs = (
        [("TAIEX", "加權指數現貨"), ("TXF", "台指期近月日盤")]
        if scope == "taiwan" else
        [("S&P 500", "標普500現貨收盤"), ("NASDAQ", "Nasdaq Composite現貨收盤"),
         ("DJIA", "道瓊現貨收盤"), ("ES", "ES（S&P 500 E-mini 指數期貨）"),
         ("NQ", "NQ（Nasdaq-100 指數期貨，與 Nasdaq Composite 不同）"),
         ("YM", "YM（道瓊 E-mini 指數期貨）"), ("SOX", "費半最近收盤（輔助）")]
    )
    data_gaps: list[dict[str, Any]] = []
    facts: list[dict[str, Any]] = []
    for ticker, name in specs:
        text, evidence, gap, qualification = _scoped_quote_detail(
            items.get(ticker), ticker, name, scope=scope, as_of=as_of,
        )
        facts.append({
            "ticker": ticker, "name": name, "text": text, "quote": evidence,
            "qualification": qualification,
        })
        if gap:
            source_error = next((
                error for error in (source_errors or [])
                if isinstance(error, dict) and str(error.get("ticker") or "").upper() == ticker
            ), {})
            data_gaps.append({
                "kind": "quote", **gap, "checked_at": as_of,
                "source_attempts": source_error.get("source_attempts", []),
            })
    supplementary_section: dict[str, Any] | None = None
    supplementary_gaps: list[dict[str, Any]] = []
    market_card_projection: dict[str, Any] | None = None
    if scope == "taiwan":
        statistics = taiwan_market_statistics if isinstance(taiwan_market_statistics, dict) else {}
        turnover_value = statistics.get("turnover")
        breadth_value = statistics.get("breadth")
        institutions_value = statistics.get("institutional_flows")
        turnover: dict[str, Any] = turnover_value if isinstance(turnover_value, dict) else {}
        breadth: dict[str, Any] = breadth_value if isinstance(breadth_value, dict) else {}
        institutions: dict[str, Any] = institutions_value if isinstance(institutions_value, dict) else {}

        def amount_fact(
            label: str, record: dict[str, Any], value_key: str, *,
            source_default: str, source_url_default: str,
        ) -> tuple[str, dict[str, Any] | None]:
            value = _finite_number(record.get(value_key))
            if value is None:
                supplementary_gaps.append({"kind": "supplementary_statistic", "name": label, "reason": "not_published_or_not_obtained"})
                return f"{label}：尚未公布或本輪未取得；不延後簡報。", None
            # The TWSE endpoints report currency amounts in NT dollars. Show
            # the human-readable amount in hundred-million NT dollars while
            # retaining the raw source value and unit in structured evidence.
            amount = value / 100_000_000
            observed = str(record.get("observed_date") or "日期未提供")
            source = str(record.get("source") or source_default)
            source_url = str(record.get("source_url") or source_url_default)
            evidence = {
                **record,
                "raw_value": value,
                "raw_unit": str(record.get("unit") or "元"),
                "display_unit": "億元",
                "display_value": amount,
                "source": source,
                "source_url": source_url,
            }
            return f"{label} {amount:,.2f} 億元（{observed}）", evidence

        turnover_text, turnover_evidence = amount_fact(
            "上市市場成交金額", turnover, "trade_value",
            source_default="TWSE FMTQIK 官方每日市場成交資訊",
            source_url_default="https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK",
        )
        institution_text, institution_evidence = amount_fact(
            "三大法人合計買賣超", institutions, "total_net",
            source_default="TWSE BFI82U 官方三大法人買賣金額統計",
            source_url_default="https://www.twse.com.tw/rwd/zh/fund/BFI82U",
        )
        advancing = _finite_number(breadth.get("advancing"))
        declining = _finite_number(breadth.get("declining"))
        if breadth.get("scope_verified") is True and advancing is not None and declining is not None:
            unchanged = _finite_number(breadth.get("unchanged"))
            breadth_text = f"市場廣度：上漲 {advancing:.0f}／下跌 {declining:.0f}"
            if unchanged is not None:
                breadth_text += f"／平盤 {unchanged:.0f}"
            breadth_source = str(breadth.get("source") or "TWSE 官方上市市場漲跌家數統計")
            breadth_date = str(breadth.get("observed_date") or "日期未提供")
            breadth_text += f"（{breadth_date}）"
            breadth_evidence = {
                **breadth,
                "source": breadth_source,
                "source_url": str(breadth.get("source_url") or "https://openapi.twse.com.tw/v1/opendata/twtazu_od"),
            }
        else:
            breadth_text = "市場廣度：尚未公布或本輪未取得／統計範圍未核實；不延後簡報。"
            breadth_evidence = None
            supplementary_gaps.append({"kind": "supplementary_statistic", "name": "市場廣度", "reason": "not_published_not_obtained_or_scope_unverified"})
        stat_facts = [
            ("turnover", "成交金額", turnover_text, turnover_evidence),
            ("breadth", "市場廣度", breadth_text, breadth_evidence),
            ("institutions", "三大法人", institution_text, institution_evidence),
        ]
        supplementary_section = {
            "title": "台股輔助統計（官方）",
            "layout": "taiwan_stats_v2",
            "facts": [entry[2] for entry in stat_facts],
            "facts_structured": [
                {"ticker": f"TW_STATS_{key.upper()}", "name": name, "text": text, "quote": evidence or {}}
                for key, name, text, evidence in stat_facts
            ],
            "why_it_matters": "成交金額、漲跌家數與三大法人是盤面背景，不取代加權指數與台指期行情。",
            "transmission": "逐項標示資料日；缺漏就說明，不估算或延後簡報。",
            "market_observation": "；".join(entry[2] for entry in stat_facts),
            "next_catalyst": "後續資料更新只更新資訊卡，不因此對同一時段再次發送 Telegram。",
            "evidence": [entry[3] for entry in stat_facts if isinstance(entry[3], dict)],
            "freshness": "各統計欄逐項標示資料日與來源",
            "confidence": "low" if supplementary_gaps else "medium",
        }
        sections = [
            {
                "title": "台股加權指數（現貨）",
                "facts": [facts[0]["text"]], "facts_structured": [facts[0]],
                "why_it_matters": facts[0]["text"] + "，加權方向決定隔日開盤氣氛與權值股承接。",
                "transmission": "現貨與台指期同向才算趨勢確認，分歧時以夜盤與外資期貨部位為準。",
                "market_observation": facts[0]["text"] if not any(g.get("ticker") == "TAIEX" for g in data_gaps) else "本輪加權指數資料缺漏。",
                "next_catalyst": "今晚美股與台指期夜盤能否延續，法人籌碼與融資變化是否背離。",
                "evidence": [facts[0]["quote"]] if facts[0]["quote"].get("price") is not None else [],
                "freshness": facts[0]["quote"].get("freshness", "unavailable"),
                "confidence": "low" if any(g.get("ticker") == "TAIEX" for g in data_gaps) else "medium",
            },
            {
                "title": "台指期近月（日盤）",
                "facts": [facts[1]["text"]], "facts_structured": [facts[1]],
                "why_it_matters": "台指期是獨立的期貨契約；必須確認近月契約月份與日盤資料口徑。",
                "transmission": "僅說明期貨自身漲跌，不與不同收盤時間的加權指數計算即時基差。",
                "market_observation": facts[1]["text"] if not any(g.get("ticker") == "TXF" for g in data_gaps) else "近月契約月份或日盤行情未核實，故不列期貨方向。",
                "next_catalyst": "結算日後由官方契約月份切換規則確認近月；未核實月份時維持缺漏。",
                "evidence": [facts[1]["quote"]] if facts[1]["quote"].get("price") is not None else [],
                "freshness": facts[1]["quote"].get("freshness", "unavailable"),
                "confidence": "low" if any(g.get("ticker") == "TXF" for g in data_gaps) else "medium",
            },
            supplementary_section,
        ]
    else:
        cash_names = ("標普500", "那斯達克綜合", "道瓊")
        cash_facts: list[dict[str, Any]] = []
        cash_dates: list[str] = []
        for fact, name in zip(facts[:3], cash_names, strict=True):
            quote_value = fact.get("quote")
            cash_quote: dict[str, Any] = quote_value if isinstance(quote_value, dict) else {}
            ticker = str(fact.get("ticker") or "")
            qualification = _quote_display_qualification(cash_quote, ticker, allow_delayed_recent_close=True)
            price = qualification["price"]
            change = qualification["change"]
            percent = qualification["change_percent"]
            quote_date = str(qualification["date"] or "")
            is_recent_close = qualification["verified"] and qualification["freshness"] == "recent_close"
            if is_recent_close:
                cash_dates.append(quote_date)
            text = (
                _format_compact_market_quote(name, price, change, percent)
                if is_recent_close else f"{name}：最近收盤行情未取得"
            )
            cash_facts.append({
                **fact,
                "name": name,
                "text": text,
                "display_change_percent": percent if is_recent_close else None,
                "display_state": "recent_close_reference" if is_recent_close else "unavailable",
                "display_date": quote_date if is_recent_close else "",
                "quote": cash_quote,
            })
        distinct_cash_dates = sorted(set(cash_dates))
        all_cash_dates = sorted({
            str(fact.get("display_date") or "")
            for fact in cash_facts
            if fact.get("display_date")
        })
        if len(distinct_cash_dates) == 1 and len(cash_dates) == 3:
            cash_header_note = f"最近收盤｜資料日 {distinct_cash_dates[0]}"
        elif len(all_cash_dates) == 1:
            cash_header_note = f"最近收盤｜可用資料日 {all_cash_dates[0]}；缺項見列"
        elif len(all_cash_dates) > 1:
            cash_header_note = "最近收盤｜各日期分組標示"
        else:
            cash_header_note = "最近收盤｜資料日未齊，見資料依據"
        cash_changes = [
            _finite_number(fact.get("display_change_percent"))
            for fact in cash_facts
        ]
        available_cash_changes = [value for value in cash_changes if value is not None]
        if available_cash_changes:
            _up = sum(1 for v in available_cash_changes if v > 0)
            _down = sum(1 for v in available_cash_changes if v < 0)
            _avg = sum(available_cash_changes) / len(available_cash_changes)
            _dir = "同向收紅" if _down == 0 and _up else "同向收黑" if _up == 0 and _down else "漲跌分歧"
            cash_takeaway = f"三大指數{_dir}（{_up}漲{_down}跌，平均 {_avg:+.2f}%），風險偏好{'偏多' if _avg > 0 else '偏空' if _avg < 0 else '中性'}。"
        else:
            cash_takeaway = "目前未取得可核實的美股現貨指數。"
        cash_section = {
            "title": "美股三大指數",
            "layout": "us_cash_v2",
            "header_note": cash_header_note,
            "facts": [fact["text"] for fact in cash_facts],
            "facts_structured": cash_facts,
            "takeaway": cash_takeaway,
            "why_it_matters": cash_takeaway,
            "transmission": "美股收盤方向直接影響台股隔日開盤與半導體權值股，夜盤與外資期貨同向才算確認。",
            "market_observation": cash_takeaway,
            "next_catalyst": "今晚美股開盤能否守住漲幅，費半與台積電 ADR 是台股連動關鍵。",
            "evidence": [fact["quote"] for fact in cash_facts if fact["quote"]],
            "freshness": "最近收盤；各指數日期與來源保留於資料依據",
            "confidence": "low" if any(g.get("ticker") in {"S&P 500", "NASDAQ", "DJIA"} for g in data_gaps) else "medium",
        }

        def is_verified_premarket_quote(quote: dict[str, Any]) -> bool:
            return _is_verified_premarket_quote(quote, as_of)

        futures_names = {
            "ES": "ES（S&P 500 指數期貨）",
            "NQ": "NQ（Nasdaq-100 指數期貨）",
            "YM": "YM（道瓊指數期貨）",
        }
        live_futures: list[dict[str, Any]] = []
        reference_futures: list[dict[str, Any]] = []
        futures_projection: list[dict[str, Any]] = []
        futures_evidence: list[dict[str, Any]] = []
        for fact in facts[3:6]:
            quote_value = fact.get("quote")
            futures_quote: dict[str, Any] = quote_value if isinstance(quote_value, dict) else {}
            ticker = str(fact.get("ticker") or "")
            name = futures_names.get(ticker, ticker)
            qualification = _quote_display_qualification(futures_quote, ticker)
            price = qualification["price"]
            change = qualification["change"]
            percent = qualification["change_percent"]
            quote_date = str(qualification["date"] or "")
            if futures_quote:
                futures_evidence.append(futures_quote)
            # Delayed premarket bars fail the generic live qualification by
            # design; the bounded premarket check above is their gate, so
            # read the raw verified fields for that branch only.
            raw_price = _finite_number(futures_quote.get("price"))
            raw_change = _finite_number(futures_quote.get("change"))
            raw_percent = _finite_number(futures_quote.get("change_percent"))
            if is_verified_premarket_quote(futures_quote) and raw_price is not None and raw_percent is not None:
                price, change, percent = raw_price, raw_change, raw_percent
                quote_date = str(futures_quote.get("quote_time") or "")[:10]
                delayed_note = (
                    f"（盤前延遲 {str(futures_quote.get('quote_time') or '')[11:16]} ET）"
                    if futures_quote.get("quote_delayed") is True else ""
                )
                live_futures.append({
                    **fact,
                    "name": name,
                    "text": _format_compact_market_quote(name, price, change, percent) + delayed_note,
                    "display_change_percent": percent,
                    "display_state": "verified_premarket",
                    "display_date": quote_date,
                    "quote": futures_quote,
                })
                futures_projection.append(live_futures[-1])
            else:
                live_futures.append({
                    **fact, "name": name, "text": f"{name}：盤前行情未取得",
                    "display_change_percent": None, "display_state": "premarket_unavailable",
                    "display_date": "", "quote": {},
                })
                if (
                    qualification["verified"]
                    and qualification["freshness"] == "recent_close"
                ):
                    reference_futures.append({
                        **fact,
                        "name": name,
                        "text": _format_compact_market_quote(name, price, change, percent),
                        "display_change_percent": percent,
                        "display_state": "recent_close_reference",
                        "display_date": quote_date,
                        "quote": futures_quote,
                    })
                    futures_projection.append(reference_futures[-1])
                else:
                    futures_projection.append({
                        **live_futures[-1],
                        "evidence": futures_quote,
                        "display_state": "premarket_unavailable",
                    })

        sox_quote_value = facts[6].get("quote")
        sox_quote: dict[str, Any] = sox_quote_value if isinstance(sox_quote_value, dict) else {}
        sox_qualification = _quote_display_qualification(sox_quote, "SOX", allow_delayed_recent_close=True)
        sox_price = sox_qualification["price"]
        sox_change = sox_qualification["change"]
        sox_percent = sox_qualification["change_percent"]
        sox_date = str(sox_qualification["date"] or "")
        sox_freshness = str(sox_qualification["freshness"])
        if sox_qualification["verified"] and sox_freshness == "recent_close":
            sox_text = _format_compact_market_quote("費半", sox_price, sox_change, sox_percent)
            sox_display_change = sox_percent
        else:
            sox_text = "費半最近收盤行情未取得"
            sox_display_change = None
        sox_fact = {
            **facts[6], "name": "費城半導體指數（輔助）", "text": sox_text,
            "display_change_percent": sox_display_change, "quote": sox_quote,
            "display_state": "recent_close_auxiliary" if sox_qualification["verified"] and sox_freshness == "recent_close" else "unavailable",
            "display_date": sox_date if sox_qualification["verified"] and sox_freshness == "recent_close" else "",
        }
        def group_quote_status(rows: list[dict[str, Any]], label: str, fallback: str) -> str:
            dates = sorted({
                str(row.get("display_date") or "")
                for row in rows
                if row.get("display_state") != "unavailable" and row.get("display_date")
            })
            if len(dates) == 1:
                return f"{label}｜資料日 {dates[0]}"
            if len(dates) > 1:
                return f"{label}｜各日期分組標示"
            return fallback

        primary_status_note = group_quote_status(
            live_futures, "盤前觀測", "盤前行情未取得可核實時間",
        )
        reference_status_note = group_quote_status(
            reference_futures, "最近收盤參考｜非盤前即時", "最近收盤日期未確認",
        )
        sox_status_note = group_quote_status(
            [sox_fact], "半導體參考｜最近收盤", "費半最近收盤資料未取得",
        )
        futures_takeaway = "期貨與半導體行情分項呈現，不跨商品合併判讀。"
        futures_section = {
            "title": "美股盤前期貨與半導體參考",
            "layout": "us_futures_sox_v2",
            "header_note": primary_status_note,
            "facts": [fact["text"] for fact in live_futures],
            "facts_structured": live_futures,
            "reference_header_note": reference_status_note,
            "reference_facts": reference_futures,
            "sox_header_note": sox_status_note,
            "supplementary_facts": [sox_fact],
            "takeaway": futures_takeaway,
            "why_it_matters": "ES、NQ、YM 是各自標的指數的期貨；NQ 對應 Nasdaq-100，不是那斯達克綜合。",
            "transmission": "期貨只呈現有明確盤前時段與時間戳的行情；費半只作最近收盤的半導體背景。",
            "market_observation": futures_takeaway,
            "next_catalyst": "美股開盤後以現貨資料確認市場表現。",
            "evidence": [*futures_evidence, sox_quote] if sox_quote else futures_evidence,
            "freshness": "期貨盤前資格與費半收盤日期逐項核實",
            "confidence": "low" if any(g.get("ticker") in {"ES", "NQ", "YM", "SOX"} for g in data_gaps) else "medium",
        }
        sections = [cash_section, futures_section]
    if scope == "taiwan" and supplementary_section is not None:
        source_pair = [sections[0]["facts_structured"][0], sections[1]["facts_structured"][0]]
        pair_facts: list[dict[str, Any]] = []
        for fact in source_pair:
            quote = fact.get("quote") if isinstance(fact.get("quote"), dict) else {}
            ticker = str(fact.get("ticker") or "")
            name = "加權現貨" if ticker == "TAIEX" else "台指期近月日盤"
            qualification_value = fact.get("qualification")
            qualification = (
                qualification_value if isinstance(qualification_value, dict)
                else _scoped_quote_qualification(quote, ticker, as_of)
            )
            verified = bool(qualification.get("verified"))
            observed = str(qualification["date"] or "")
            freshness = str(qualification["freshness"])
            percent = qualification["change_percent"]
            point_change = qualification["change"]
            price = qualification["price"]
            text = (
                _format_compact_market_quote(name, price, point_change, percent)
                if verified else f"{name}：未取得可核對資料"
            )
            if verified and observed and _same_market_date(observed, as_of, "Asia/Taipei") is False:
                # A previous-session close must never read as today's:
                # 2026-12-21 post-close showed the 12/18 TXF close bare.
                text += f"（{observed}，非今日）"
            if ticker == "TAIEX":
                if qualification.get("state") == "historical_reference":
                    freshness_note = "最近已核實歷史參考｜非今日／非即時"
                elif freshness == "recent_close":
                    freshness_note = "最近收盤"
                elif freshness == "live":
                    freshness_note = "盤中行情"
                else:
                    freshness_note = "行情未核實"
                status_note = (
                    f"現貨｜{freshness_note}｜資料日 {observed}"
                    if verified else "現貨｜行情未核實｜資料日期不採信"
                )
            elif verified and freshness == "historical_reference":
                status_note = f"期貨｜最近已核實日盤參考｜資料日 {observed}｜非今日／非即時"
            elif verified and freshness == "recent_close":
                day_status = "非即時" if qualification["is_today"] else "非今日／非即時"
                status_note = f"期貨｜最近已核實日盤｜資料日 {observed}｜{day_status}"
            elif verified:
                status_note = f"期貨｜日盤行情｜資料日 {observed}"
            else:
                status_note = "期貨｜行情或近月契約未核實"
            pair_facts.append({
                **fact,
                "text": text,
                "quote": quote,
                "status_note": status_note,
                "display_state": qualification.get("state") if verified else "unavailable",
                "display_change_percent": percent if verified else None,
                "display_date": observed,
                "display_is_today": (
                    qualification.get("is_today") if ticker == "TXF"
                    else _same_market_date(observed, as_of, "Asia/Taipei")
                ),
                "routine_eligible": bool(qualification.get("routine_eligible", verified)),
                "alert_eligible": bool(qualification.get("alert_eligible")),
                "qualification_reason": str(
                    qualification.get("reason") or qualification.get("qualification_reason") or ""
                ),
            })

        pair_dates = [str(item.get("display_date") or "") for item in pair_facts]
        pair_eligible = [
            item.get("display_state") in {"live", "recent_close", "historical_reference"}
            for item in pair_facts
        ]
        pair_changes = [
            _finite_number(item.get("display_change_percent"))
            for item in pair_facts
        ]
        if not all(pair_eligible):
            pair_takeaway = "現貨與期貨各自呈現，不合併比較。"
        elif not pair_dates[0] or pair_dates[0] != pair_dates[1]:
            pair_takeaway = "現貨與期貨各自呈現，不合併比較。"
        elif pair_changes[0] is None or pair_changes[1] is None:
            pair_takeaway = "漲跌幅分項呈現，不合併比較。"
        elif pair_facts[0].get("display_state") != pair_facts[1].get("display_state"):
            pair_takeaway = "現貨與期貨各自呈現，不合併比較。"
        elif pair_changes[0] * pair_changes[1] < 0:
            pair_takeaway = "現貨與期貨方向不同，各自呈現；不比較點位差。"
        elif pair_changes[0] == 0 or pair_changes[1] == 0:
            pair_takeaway = "至少一項行情持平，各自呈現；不比較點位差。"
        else:
            direction = "同漲" if pair_changes[0] > 0 else "同跌"
            pair_takeaway = f"現貨與期貨方向{direction}；仍為不同商品，不比較點位差。"
        pair_date_labels: list[str] = []
        for index, item in enumerate(pair_facts):
            label = "現貨" if index == 0 else "期貨"
            observed = str(item.get("display_date") or "")
            if not observed:
                pair_date_labels.append(f"{label}日期未核實")
                continue
            state = str(item.get("display_state") or "")
            if state == "historical_reference" or item.get("display_is_today") is False:
                date_status = "（非今日／非即時）"
            elif state == "recent_close":
                date_status = "（非即時）"
            else:
                date_status = ""
            pair_date_labels.append(f"{label} {observed}{date_status}")
        pair_section = {
            "title": "台股現貨與台指期",
            "layout": "taiwan_pair_v2",
            "facts": [item["text"] for item in pair_facts],
            "facts_structured": pair_facts,
            "presentation_version": "market-card-v3",
            # The date footer exists only to label stale (non-today) values;
            # same-day data must not carry it (original UI contract).
            "date_footer": (
                "｜".join(pair_date_labels)
                if any(item.get("display_is_today") is False for item in pair_facts)
                else ""
            ),
            "sentiments": list(market_sentiments or []),
            "status_notes": [item["status_note"] for item in pair_facts],
            "header_note": "；".join(item["status_note"] for item in pair_facts),
            "takeaway": pair_takeaway,
            "why_it_matters": "加權指數是上市現貨；台指期是獨立近月契約。",
            "transmission": "分列各自漲跌與交易日；不同日期不合併判讀，也不計算不同收盤時間的即時基差。",
            "market_observation": "；".join(item["text"] for item in pair_facts),
            "next_catalyst": "下一個可核實的台股現貨與台指期日盤收盤。",
            "evidence": [item["quote"] for item in pair_facts if item["quote"].get("price") is not None],
            "freshness": "現貨與期貨分別標示資料日期與來源",
            "confidence": "low" if data_gaps else "medium",
        }
        stats_records: list[tuple[str, str, dict[str, Any] | None]] = [
            ("turnover", "成交金額", turnover_evidence),
            ("breadth", "漲跌家數", breadth_evidence),
            ("institutions", "三大法人合計", institution_evidence),
        ]
        compact_stats: list[dict[str, Any]] = []
        for key, name, compact_evidence in stats_records:
            if not isinstance(compact_evidence, dict):
                text = f"{name}：未公布或本輪未取得"
                quote = {}
            elif key == "turnover":
                text = f"{name} {float(compact_evidence['display_value']):,.2f} 億元"
                quote = compact_evidence
            elif key == "breadth":
                advancing = _finite_number(compact_evidence.get("advancing"))
                declining = _finite_number(compact_evidence.get("declining"))
                unchanged = _finite_number(compact_evidence.get("unchanged"))
                text = f"{name} 上漲 {advancing:.0f}／下跌 {declining:.0f}" if advancing is not None and declining is not None else f"{name}：未核實"
                if unchanged is not None:
                    text += f"／平盤 {unchanged:.0f}"
                quote = compact_evidence
            else:
                display_value = compact_evidence.get("display_value")
                net = float(display_value if display_value is not None else float(compact_evidence["raw_value"]) / 100_000_000)
                text = f"{name} {'買超' if net > 0 else '賣超' if net < 0 else '相抵'} {abs(net):,.2f} 億元"
                quote = compact_evidence
            stat_date = str(compact_evidence.get("observed_date") or "") if isinstance(compact_evidence, dict) else ""
            if stat_date and _same_market_date(stat_date, as_of, "Asia/Taipei") is False:
                text += f"（{stat_date}，非今日）"
            compact_stats.append({
                "ticker": f"TW_STATS_{key.upper()}",
                "name": name,
                "text": text,
                "statistic_kind": key,
                "display_date": str(compact_evidence.get("observed_date") or "") if isinstance(compact_evidence, dict) else "",
                "quote": quote,
            })
        stat_dates = {
            str(row.get("observed_date") or "")
            for _key, _name, row in stats_records
            if isinstance(row, dict) and row.get("observed_date")
        }
        if len(stat_dates) > 1:
            stats_takeaway = "各項統計分項呈現，不合併比較。"
        elif isinstance(breadth_evidence, dict):
            advancing = _finite_number(breadth_evidence.get("advancing"))
            declining = _finite_number(breadth_evidence.get("declining"))
            flow = _finite_number(institutions.get("total_net"))
            breadth_note = (
                "下跌家數較多" if advancing is not None and declining is not None and declining > advancing
                else "上漲家數較多" if advancing is not None and declining is not None and advancing > declining
                else "上漲與下跌家數相同" if advancing is not None and declining is not None
                else "盤面廣度未核實"
            )
            flow_note = (
                f"；三大法人合計{'買超' if flow > 0 else '賣超' if flow < 0 else '買賣相抵'} {abs(flow) / 100_000_000:,.2f} 億元"
                if flow is not None else ""
            )
            stats_takeaway = f"{breadth_note}{flow_note}；只作盤面背景，不單獨推論指數方向。"
        else:
            stats_takeaway = "官方統計只作輔助背景；缺項不估算，也不延後簡報。"
        stats_section = {
            **supplementary_section,
            "layout": "taiwan_stats_v2",
            "facts": [item["text"] for item in compact_stats],
            "facts_structured": compact_stats,
            "takeaway": stats_takeaway,
            "market_observation": "；".join(item["text"] for item in compact_stats),
            "evidence": [item["quote"] for item in compact_stats if item["quote"]],
        }
        sections = [pair_section, stats_section]
        market_card_projection = {
            "version": "taiwan-market-cards-v2",
            "market_scope": "taiwan",
            "slot": slot,
            "market_date": pair_dates[0] if pair_dates[0] and pair_dates[0] == pair_dates[1] else None,
            "release_id": release_id,
            "snapshot_id": snapshot_id,
            "instruments": pair_facts,
            "sentiments": list(market_sentiments or []),
            "takeaway": pair_takeaway,
            "cards": sections,
        }
    elif scope == "us":
        cash_date = distinct_cash_dates[0] if len(distinct_cash_dates) == 1 and len(cash_dates) == 3 else None
        market_card_projection = {
            "version": "us-market-cards-v2",
            "market_scope": "us",
            "slot": slot,
            "sentiments": list(market_sentiments or []),
            "market_date": cash_date,
            "release_id": release_id,
            "snapshot_id": snapshot_id,
            "instruments": [
                *cash_facts,
                *futures_projection,
                sox_fact,
            ],
            "takeaway": "；".join([cash_takeaway, futures_takeaway]),
            "cards": sections,
        }

    narrative_section = "taiwan" if scope == "taiwan" else "us_market"
    for section in sections:
        section_evidence = [
            row for row in section.get("evidence", []) if isinstance(row, dict)
        ]
        section_facts = [str(value) for value in section.get("facts", []) if value]
        section_rows = [
            item for item in section.get("facts_structured", [])
            if isinstance(item, dict)
        ]
        missing = [
            str(gap.get("name") or gap.get("ticker") or "行情資料")
            for gap in data_gaps
            if any(str(gap.get("ticker") or "") == str(item.get("ticker") or "") for item in section_rows)
        ]
        section["narrative"] = build_narrative(
            slot=slot,
            section=narrative_section,
            as_of=as_of,
            facts=section_facts,
            quote_evidence=section_evidence,
            themes=[],
            statistics=(taiwan_market_statistics or {}) if section is supplementary_section else None,
            limitations=missing,
        )
        section["highlights"] = section["narrative"].get("highlights", [])
        section["details"] = section["narrative"].get("details", [])
        section["limitations"] = section["narrative"].get("limitations", [])
    critical_tickers = [ticker for ticker, _name in specs]
    missing_tickers = [
        str(gap.get("ticker") or "") for gap in data_gaps
        if str(gap.get("ticker") or "") in critical_tickers
    ]
    # User principle: a report missing most of its critical fields is worse
    # than no report. Over half missing fails the gate; callers must not
    # publish or send it, and must record the reason instead.
    quality_gate = {
        "passed": len(missing_tickers) * 2 <= len(critical_tickers),
        "critical_fields": critical_tickers,
        "missing_fields": missing_tickers,
        "missing_ratio": round(len(missing_tickers) / len(critical_tickers), 3) if critical_tickers else 0,
        "reason": "" if len(missing_tickers) * 2 <= len(critical_tickers)
        else "critical_fields_missing_majority",
    }
    return {
        "quality_gate": quality_gate,
        "ruleset": "market_scoped_card_v2" if scope in {"taiwan", "us"} else "market_scoped_card_v1",
        "narrative_version": NARRATIVE_VERSION,
        "market_scope": scope,
        "market_card_projection": market_card_projection,
        "evidence_as_of": as_of,
        "overall_stance": "insufficient_evidence" if data_gaps else "market_specific_observation",
        "confidence": "low" if data_gaps else "medium",
        "sections": sections,
        "missing_evidence": [gap["name"] if "name" in gap else gap["ticker"] for gap in [*data_gaps, *supplementary_gaps]],
        "system_analysis": {
            "data_gaps": [*data_gaps, *supplementary_gaps],
            "note": "行情缺漏逐項揭露；不以舊值或其他市場替代。",
        },
    }


def _scoped_observations(analysis: dict[str, Any]) -> list[dict[str, str]]:
    projection = analysis.get("market_card_projection")
    projected_cards = projection.get("cards") if isinstance(projection, dict) else None
    sections = projected_cards if isinstance(projected_cards, list) else analysis.get("sections")
    if not isinstance(sections, list):
        return []
    cards: list[dict[str, str]] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        facts = [str(item).strip() for item in section.get("facts", []) if str(item).strip()]
        for field in ("reference_facts", "supplementary_facts"):
            facts.extend(
                str(item.get("text") or "").strip()
                for item in section.get(field, [])
                if isinstance(item, dict) and str(item.get("text") or "").strip()
            )
        source_parts = []
        for field in ("facts_structured", "reference_facts", "supplementary_facts"):
            for fact in section.get(field, []):
                quote = fact.get("quote") if isinstance(fact, dict) else None
                if isinstance(quote, dict):
                    source = (
                        quote.get("source_url") or quote.get("source") or quote.get("quote_source")
                        or quote.get("source_label") or quote.get("source_name")
                    )
                    if source:
                        source_parts.append(str(source))
        cards.append(_card(
            str(section.get("title") or "市場觀察"),
            # One market/statistic per line: newline-separated facts, the
            # app renders each on its own line instead of one crowded row.
            "\n".join(facts) or "本輪未取得可核對資料。",
            str(section.get("why_it_matters") or "僅以目標市場可核對資料說明。"),
            str(section.get("transmission") or "不以其他市場行情替代。"),
            str(section.get("next_catalyst") or "等待下一筆目標市場可核對資料。"),
            source_note="；".join(source_parts),
        ))
    return cards


# --- Preview-spec scheduled brief (user-approved format) -----------------
# Five daily reports follow the preview the user approved: emoji sections,
# Taiwan-investor fields first, a calendar line and a risk line.  A report
# missing any required field is suppressed whole (quality gate), never sent
# with holes.  Consensus Radar is produced by its own repository.
_PREVIEW_REQUIRED: dict[str, tuple[str, ...]] = {
    "morning": ("DJIA", "S&P 500", "NASDAQ", "SOX", "TSM", "NVDA", "TXF"),
    "pre_open": ("TAIEX", "TXF", "2330", "006208"),
    "post_close": ("TAIEX", "TPEx", "2330", "006208", "00685L"),
    "us_premarket": ("NQ", "ES", "YM", "NVDA", "TSM", "TXF"),
}
_PREVIEW_TITLES = {
    "morning": "☀️ 晨報",
    "pre_open": "📊 台股盤前",
    "post_close": "📊 台股盤後",
    "us_premarket": "🌙 美股盤前",
}
_PREVIEW_NAMES = {
    "TAIEX": "加權", "TPEx": "櫃買", "TXF": "台指期", "2330": "台積電",
    "006208": "006208", "00685L": "00685L", "DJIA": "道瓊",
    "S&P 500": "S&P 500", "NASDAQ": "Nasdaq", "SOX": "費半",
    "ES": "S&P期貨", "NQ": "那指期貨", "YM": "道瓊期貨",
    "NVDA": "NVDA", "TSM": "TSM ADR", "AVGO": "AVGO", "TSLA": "TSLA",
    "USD/TWD": "台幣", "US10Y": "美債10年",
}


def _delayed_note(row: dict[str, Any], as_of: Any = None) -> str:
    """Honest lag label: only for a live/premarket bar that is behind.

    A completed-session close (freshness=recent_close: 昨收/收盤) is not
    "delayed" even though several official-close builders set
    quote_delayed=True as an alert-safety flag — labelling every close
    （延遲） taught the reader to ignore the label (2026-12-25).  A truly
    lagging intraday bar keeps the label, with its lag in minutes.
    """
    if row.get("quote_delayed") is not True:
        return ""
    freshness = str(row.get("freshness") or row.get("data_status") or "").casefold()
    if freshness in {"recent_close", "historical_reference", "最近收盤"}:
        return ""
    try:
        observed = datetime.fromisoformat(str(row.get("quote_time") or "").replace("Z", "+00:00"))
        reference = datetime.fromisoformat(str(as_of or "").replace("Z", "+00:00"))
        if observed.tzinfo is not None and reference.tzinfo is not None:
            lag_minutes = round((reference - observed).total_seconds() / 60)
            if lag_minutes >= 2:
                return f"（延遲約{lag_minutes}分）"
            return ""
    except (TypeError, ValueError, OverflowError):
        pass
    return "（延遲）"


def _preview_quote_line(row: dict[str, Any] | None, ticker: str, as_of: Any = None) -> str | None:
    if not isinstance(row, dict):
        return None
    qualification = _quote_display_qualification(
        row, ticker, allow_delayed_recent_close=True,
    )
    price = qualification.get("price")
    percent = qualification.get("change_percent")
    if price is None or percent is None:
        # Premarket futures / representative stocks may be exchange-delayed
        # live bars; accept a bounded delayed bar with an explicit label.
        raw_price = _finite_number(row.get("price"))
        raw_percent = _finite_number(row.get("change_percent"))
        if (
            raw_price is None or raw_percent is None
            or row.get("stale_used") is True
            or str(row.get("freshness") or row.get("data_status") or "").casefold()
            not in {"live", "recent_close"}
        ):
            return None
        price, percent = raw_price, raw_percent
    name = _PREVIEW_NAMES.get(ticker, ticker)
    stale_note = _stale_date_note(row, as_of)
    # A quote two or more days old (holiday/weekend carry-over) is labelled
    # with its date instead of a lag label: "（延遲）" on a 12/24 night-session
    # close shown 12/26 read as today's delayed quote (2026-12-26 screenshot).
    note = stale_note or _delayed_note(row, as_of)
    return f"{name} {price:,.2f}（{percent:+.2f}%）{note}"


def _stale_date_note(row: dict[str, Any], as_of: Any = None) -> str:
    """「（MM/DD，非今日）」 when the quote is ≥2 days older than the snapshot.

    One day old is the normal 昨收/昨夜盤 reference and stays unlabelled;
    two or more days means a holiday/weekend carry-over that must not read
    as today's quote.
    """
    try:
        observed = datetime.fromisoformat(
            str(row.get("quote_date") or row.get("quote_time") or "").replace("Z", "+00:00")
        ).date()
        reference = datetime.fromisoformat(str(as_of or "").replace("Z", "+00:00")).date()
    except (TypeError, ValueError, OverflowError):
        return ""
    if (reference - observed).days >= 2:
        return f"（{observed:%m/%d}，非今日）"
    return ""



# Focus-line hygiene lives in src.headline_clean so the focus line, the
# macro event list, event cards and the session-news headline all strip
# the same packaging titles and publisher tails.


def _preview_event_titles(snapshot: dict[str, Any], limit: int = 1) -> list[str]:
    """One one-sentence focus summary: the single most important item.

    Non-Taiwan/supply-chain disaster alerts (e.g. an English GDACS red flood
    alert with no stated market link) never enter the focus line. Each kept
    item is one short summary sentence, not a raw title string.
    """
    candidates: list[tuple[float, int, str]] = []
    events = snapshot.get("events")
    items = events.get("items") if isinstance(events, dict) else events
    if isinstance(items, list):
        for order, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            text_blob = " ".join(
                str(item.get(key) or "")
                for key in ("title", "headline", "source", "source_key", "short_label")
            ).lower()
            is_disaster = any(
                term in text_blob
                for term in ("gdacs", "重大災害", "disaster", "earthquake", "tsunami", "flood alert", "黑天鵝")
            )
            taiwan_relevant = item.get("taiwan_relevant") is True or any(
                term in text_blob
                for term in ("台灣", "taiwan", "台股", "供應鏈", "半導體", "台積電")
            )
            if is_disaster and not taiwan_relevant and item.get("market_sync_confirmed") is not True:
                continue
            # First field with a substantive event wins; packaging titles
            # (小編精選/懶人包) are skipped even when ranked most important.
            sentence = ""
            for key in ("brief_summary", "summary", "title", "headline", "what_happened"):
                candidate = _clean_focus_sentence(str(item.get(key) or "").strip())
                if candidate and not _is_junk_focus(candidate):
                    sentence = candidate
                    break
            if not sentence:
                continue
            # English-only headlines are not a readable focus summary.
            if not re.search(r"[\u4e00-\u9fff]", sentence):
                continue
            # Never hard-cut a sentence into a half clause (「…大漲1083」):
            # an over-long or digit-ending fragment is skipped whole so a
            # shorter complete candidate can win instead.
            if len(sentence) > 96 or re.search(
                r"(?:大漲|大跌|上漲|下跌|漲幅|跌幅|升至|降至)\d+(?:\.\d+)?$", sentence
            ) or sentence[-1] in "、，：；「『（【":
                continue
            if any(sentence == existing for _s, _o, existing in candidates):
                continue
            # Rank so the single kept item is the most important one:
            # numeric/vendor importance first, then risk level, market
            # sync confirmation and Taiwan relevance; stable by order.
            score = 0.0
            for key in ("importance", "vendor_importance", "prstk_risk"):
                value = _finite_number(item.get(key))
                if value is not None:
                    score = max(score, value)
            level = str(item.get("risk_level") or item.get("importance") or "").casefold()
            score += {"critical": 9, "high": 7, "high-risk": 7, "medium": 4, "normal": 1, "low": 0}.get(level, 0)
            if item.get("market_sync_confirmed") is True:
                score += 2
            if taiwan_relevant:
                score += 1
            candidates.append((score, order, sentence))
    candidates.sort(key=lambda entry: (-entry[0], entry[1]))
    return [sentence for _s, _o, sentence in candidates[:limit]]

def build_preview_message(
    snapshot: dict[str, Any], slot: str | None,
) -> tuple[str, dict[str, Any]]:
    """Assemble the preview-spec report; return (text, quality_gate)."""
    slot_key = str(slot or "")
    required = _PREVIEW_REQUIRED.get(slot_key, ())
    rows: dict[str, dict[str, Any]] = {}
    for key in ("indices", "quotes", "macro_quotes"):
        values = snapshot.get(key)
        if isinstance(values, list):
            for item in values:
                if isinstance(item, dict) and item.get("ticker"):
                    rows.setdefault(str(item["ticker"]), item)
    snapshot_as_of = str(snapshot.get("as_of") or snapshot.get("fetched_at") or "")
    lines_by_ticker = {
        ticker: _preview_quote_line(rows.get(ticker), ticker, snapshot_as_of)
        for ticker in {*required, *_PREVIEW_NAMES}
    }
    missing = [ticker for ticker in required if not lines_by_ticker.get(ticker)]
    gate = {
        "passed": not missing,
        "critical_fields": list(required),
        "missing_fields": missing,
        "missing_ratio": round(len(missing) / len(required), 3) if required else 0,
        "reason": "" if not missing else "preview_required_fields_missing",
    }
    if slot_key not in _PREVIEW_TITLES:
        return "", gate
    as_of = str(snapshot.get("as_of") or snapshot.get("fetched_at") or "")
    date_label = as_of[5:10].replace("-", "/") if len(as_of) >= 10 else ""
    title = f"{_PREVIEW_TITLES[slot_key]}｜{date_label}".rstrip("｜")
    risk_raw = snapshot.get("risk")
    risk: dict[str, Any] = risk_raw if isinstance(risk_raw, dict) else {}
    us_raw = risk.get("us")
    us_risk: dict[str, Any] = us_raw if isinstance(us_raw, dict) else {}
    vix_raw = us_risk.get("vix")
    vix: dict[str, Any] = vix_raw if isinstance(vix_raw, dict) else {}
    vix_value = _finite_number(vix.get("value") or vix.get("price"))
    sentiment_raw = us_risk.get("sentiment")
    sentiment: dict[str, Any] = sentiment_raw if isinstance(sentiment_raw, dict) else {}
    fear_greed = _finite_number(sentiment.get("score"))
    events = _preview_event_titles(snapshot)
    focus = "；".join(events) if events else "無重大焦點"
    # No verified economic-calendar source feeds this snapshot, so the
    # calendar line must not recycle the news/focus titles (that printed
    # the same headlines twice). Say so plainly instead.
    calendar = "無已核實重大排程"
    statistics_raw = snapshot.get("taiwan_market_statistics")
    statistics: dict[str, Any] = statistics_raw if isinstance(statistics_raw, dict) else {}
    turnover_raw = statistics.get("turnover")
    turnover: dict[str, Any] = turnover_raw if isinstance(turnover_raw, dict) else {}
    breadth_raw = statistics.get("breadth")
    breadth: dict[str, Any] = breadth_raw if isinstance(breadth_raw, dict) else {}
    flows_raw = statistics.get("institutional_flows")
    flows: dict[str, Any] = flows_raw if isinstance(flows_raw, dict) else {}

    def joined(tickers: tuple[str, ...]) -> str:
        return "｜".join(
            str(lines_by_ticker[ticker]) for ticker in tickers if lines_by_ticker.get(ticker)
        )

    body: list[str] = [title]
    if slot_key == "morning":
        body.append("🇺🇸 美股昨收")
        body.append(joined(("DJIA", "S&P 500")))
        body.append(joined(("NASDAQ", "SOX")))
        body.append(joined(("TSM", "NVDA", "TSLA")))
        body.append(f"🌙 台指期夜盤：{joined(('TXF',))}")
        # One-line direction from yesterday's verified moves only.
        def _pct(ticker: str) -> float | None:
            row = rows.get(ticker)
            return _finite_number(row.get("change_percent")) if isinstance(row, dict) else None

        us_moves = [value for value in (_pct(t) for t in ("DJIA", "S&P 500", "NASDAQ", "SOX")) if value is not None]
        txf_move = _pct("TXF")
        if us_moves and txf_move is not None:
            score = sum(us_moves) / len(us_moves) + txf_move
            if score >= 0.5:
                direction, watch = "偏多", "觀察台積電與費半延續、開盤量能是否放大"
            elif score <= -0.5:
                direction, watch = "偏空", "觀察台指期是否止穩、權值股賣壓是否收斂"
            else:
                direction, watch = "觀望", "美股與夜盤方向未一致，等開盤量價確認"
            body.append(f"🧭 今日方向：{direction}（{watch}；非投資建議）")
        body.append(f"🇹🇼 今日焦點：{focus}")
        body.append(f"📅 行事曆：{calendar}")
    elif slot_key == "pre_open":
        body.append(f"加權昨收：{joined(('TAIEX', 'TPEx'))}")
        body.append(f"台指期夜盤：{joined(('TXF',))}（預估開盤方向看夜盤漲跌）")
        body.append(f"🔥 權值與ETF：{joined(('2330', '006208', '00685L'))}")
        body.append(f"💱 {joined(('USD/TWD',))}｜外資動向看開盤匯市與期貨部位")
        body.append(f"🇹🇼 今日焦點：{focus}")
        body.append(f"📅 今日行事曆：{calendar}")
        body.append("⚠️ 盤中盯：開盤量能、台積電站穩、漲停家數擴散")
    elif slot_key == "post_close":
        body.append(f"加權收盤：{joined(('TAIEX', 'TPEx'))}")
        report_date = as_of[:10]
        def stats_date_note(component: dict[str, Any]) -> str:
            observed = str(component.get("observed_date") or "")
            return f"（{observed[5:].replace('-', '/')}，非今日）" if observed and observed != report_date else ""
        detail = []
        trade_value = _finite_number(turnover.get("trade_value"))
        if trade_value is not None:
            detail.append(f"成交 {trade_value / 1e8:,.0f} 億{stats_date_note(turnover)}")
        if breadth.get("advancing") is not None and breadth.get("declining") is not None:
            detail.append(f"上漲 {breadth['advancing']} 家／下跌 {breadth['declining']} 家{stats_date_note(breadth)}")
        if detail:
            body.append("｜".join(detail))
        total_net = _finite_number(flows.get("total_net"))
        if total_net is not None:
            body.append(f"🏦 三大法人合計 {total_net / 1e8:+,.1f} 億{stats_date_note(flows)}")
        body.append(f"⭐ 權值與ETF：{joined(('2330', '006208', '00685L'))}")
        body.append(f"💱 {joined(('USD/TWD',))}")
        body.append(f"🇹🇼 今日焦點：{focus}")
        body.append(f"📅 明日行事曆：{calendar}")
    else:  # us_premarket
        body.append(f"期貨三指數：{joined(('NQ', 'ES', 'YM'))}")
        body.append(f"NVDA/TSM ADR 盤前：{joined(('NVDA', 'TSM', 'AVGO'))}")
        body.append(f"🇹🇼 台股連動：台指期夜盤 {joined(('TXF',))}，明日半導體/AI鏈看費半與 TSM ADR 收盤")
        body.append(f"📅 今晚重點：{focus}")
        body.append(f"📅 明日：{calendar}")
    risk_parts = []
    if vix_value is not None:
        risk_parts.append(f"VIX {vix_value:.2f}")
    if fear_greed is not None:
        risk_parts.append(f"CNN恐慌貪婪 {fear_greed:.0f}")
    if slot_key != "morning" and lines_by_ticker.get("US10Y"):
        risk_parts.append(lines_by_ticker["US10Y"] or "")
    if slot_key != "pre_open":
        body.append("⚠️ 風險：" + ("｜".join(risk_parts) if risk_parts else "波動與情緒指標待核實"))
    return "\n".join(line for line in body if line.strip()), gate



def build_briefing_snapshot(snapshot: dict[str, Any], slot: str | None = None) -> dict[str, Any]:
    """Create one detailed card payload for the Mini App, without advice."""
    slot = slot or "morning"
    market_scope = market_scope_for_slot(slot)
    preview_source = snapshot
    snapshot = scope_snapshot(snapshot, slot)
    event_block = snapshot.get("events")
    event_rows = event_block.get("items") if isinstance(event_block, dict) else []
    events = [item for item in event_rows if isinstance(item, dict)] if isinstance(event_rows, list) else []
    indices = snapshot.get("indices") or []
    quotes = snapshot.get("quotes") or []
    macro_quotes = snapshot.get("macro_quotes") or []
    risk = snapshot.get("risk") or {}
    all_items = {item.get("ticker"): item for item in [*indices, *quotes, *macro_quotes] if item.get("ticker")}
    if market_scope:
        names = {
            "TAIEX": ("加權指數現貨", "點"), "TXF": ("台指期近月", "點"),
            "S&P 500": ("標普500現貨", "點"), "NASDAQ": ("Nasdaq Composite現貨", "點"),
            "DJIA": ("道瓊現貨", "點"), "ES": ("S&P 500 E-mini期貨", "點"),
            "NQ": ("Nasdaq-100指數期貨", "點"), "YM": ("道瓊E-mini期貨", "點"),
            "SOX": ("費半輔助指數", "點"),
        }
        cards = []
        for ticker in SCOPED_TICKER_ORDER[market_scope]:
            item = all_items.get(ticker)
            if item is None:
                name, currency = names[ticker]
                item = _placeholder(ticker, name, currency)
                item["market"] = market_scope
            cards.append(item)
    else:
        cards = [all_items[ticker] for ticker in GLOBAL_TICKERS if all_items.get(ticker)]
    observations = _market_observations(all_items, risk, events)
    briefing_data_as_of = snapshot.get("as_of") or snapshot.get("fetched_at") or snapshot.get("created_at") or snapshot.get("generated_at")
    from src.market_sentiment import project_market_sentiments
    market_sentiments = project_market_sentiments(
        risk, market_scope=market_scope, as_of=briefing_data_as_of,
    )
    if briefing_data_as_of:
        for observation in observations:
            observation["data_as_of"] = briefing_data_as_of
    market_topics, dynamic_markets = _market_topics(all_items, events)
    if market_scope == "taiwan":
        market_topics = [{"title": "台股盤後", "items": cards}]
        dynamic_markets = []
    elif market_scope == "us":
        market_topics = [
            {"title": "美股三大指數｜最近收盤", "items": cards[:3]},
            {"title": "美股盤前期貨與半導體參考", "items": cards[3:]},
        ]
        dynamic_markets = []
    lead = events[0] if events else (observations[0] if observations else {"title": "市場資料狀態"})
    from src.intelligence_pipeline import build_intelligence_context

    observed_quotes = [*indices, *quotes, *macro_quotes]
    watchlist = (
        [ticker for ticker in SCOPED_TICKER_ORDER[market_scope] if ticker in all_items]
        if market_scope else
        [ticker for ticker in ("TAIEX", "NASDAQ", "SOX", "DJIA") if ticker in all_items]
    )
    public_watchlist = {ticker: round(1 / len(watchlist), 6) for ticker in watchlist} if watchlist else {}
    raw_macro = None if market_scope else snapshot.get("macro")
    macro_input = None
    if isinstance(raw_macro, dict):
        # Forward partial macro observations so the surprise engine can expose
        # `insufficient_evidence` instead of silently turning them into
        # `not_provided`.  Unknown producer fields are intentionally ignored.
        macro_input = {
            key: raw_macro[key]
            for key in (
                "expected", "actual", "previous", "historical_std",
                "revision", "release_time", "source_url",
            )
            if key in raw_macro
        }
    # The public release keeps every sanitized external row for lineage and
    # Creator display.  The shared market-event classifier consumes only the
    # FinancialJuice subset; editorial Creator observations use their own
    # attributed-content lane below.
    raw_external = snapshot.get("financialjuice_observations")
    if not isinstance(raw_external, list):
        raw_external = snapshot.get("external_observations")
    external_input = raw_external if isinstance(raw_external, list) else []
    intelligence = build_intelligence_context(
        lead if isinstance(lead, dict) else {"title": "briefing"},
        observed_quotes,
        external_observations=external_input,
        macro=macro_input,
        regime_factors=_regime_factors(all_items, risk),
        contagion_observations=_contagion_inputs(all_items, risk),
        stress_exposures=public_watchlist,
        advice_context={"general_research": True},
    )
    from src.production_integration import bind_intelligence

    intelligence = bind_intelligence(
        intelligence,
        snapshot=snapshot,
        observations=observed_quotes,
        policy_version=snapshot.get("policy_version"),
    )
    from src.creator_intelligence_pipeline import build_creator_intelligence_release
    from src.event_feedback import build_feedback_contract
    from src.paper_portfolio import build_paper_portfolio_snapshot, update_paper_observations

    research = {} if market_scope else (snapshot.get("research_report") or {})
    paper_portfolio = build_paper_portfolio_snapshot(
        research.get("candidates", []) if isinstance(research, dict) else [],
        observed_quotes,
        release_id=snapshot.get("release_id"),
    )
    # Historical closes are optional.  When a point-in-time archive is
    # available, update the same release-bound paper observations; otherwise
    # keep horizons explicitly pending instead of estimating returns.
    paper_history = snapshot.get("paper_portfolio_history")
    if isinstance(paper_history, dict) and paper_portfolio.get("records"):
        paper_portfolio["records"] = update_paper_observations(
            paper_portfolio["records"], paper_history
        )
        completed = sum(
            len(record.get("completed_horizons") or [])
            for record in paper_portfolio["records"]
        )
        paper_portfolio["tracking"] = {
            "status": "updated",
            "completed_horizon_count": completed,
            "history_source": "snapshot.paper_portfolio_history",
        }
    else:
        paper_portfolio["tracking"] = {
            "status": "pending",
            "completed_horizon_count": 0,
            "history_source": None,
        }
    feedback_events = [
        build_feedback_contract(event)
        for event in events[:10]
        if isinstance(event, dict)
    ]
    if not feedback_events:
        feedback_events = [build_feedback_contract({"event_type": "briefing"})]
    creator_release = None
    creator_records = None if market_scope else snapshot.get("creator_insights")
    if isinstance(creator_records, list):
        creator_result = build_creator_intelligence_release(
            [item for item in creator_records if isinstance(item, dict)],
            parent_manifest={
                "release_id": snapshot.get("release_id"),
                "market_snapshot_id": snapshot.get("market_snapshot_id"),
                "research_snapshot_id": snapshot.get("research_snapshot_id"),
                "event_snapshot_id": snapshot.get("event_snapshot_id"),
            },
            market_snapshot={
                "snapshot_id": snapshot.get("market_snapshot_id"),
                "as_of": snapshot.get("as_of") or snapshot.get("fetched_at") or snapshot.get("created_at"),
                "quotes": [*indices, *quotes, *macro_quotes],
            },
            research_snapshot=snapshot.get("research_report") if isinstance(snapshot.get("research_report"), dict) else None,
            event_snapshot={
                "snapshot_id": snapshot.get("event_snapshot_id"),
                "as_of": snapshot.get("as_of") or snapshot.get("fetched_at") or snapshot.get("created_at"),
                "events": [item for item in events if isinstance(item, dict)],
            },
            batch_as_of=(snapshot.get("fetched_at") or snapshot.get("created_at")) if (slot or "").casefold() == "morning" else None,
        )
        creator_release = creator_result["artifact"]
    from src.market_digest import build_market_digest

    digest = build_market_digest(snapshot, slot or "morning", intelligence=intelligence, risk=risk)
    # Re-project the fixed observation cards from the same digest used by
    # Telegram and the top summary.  Passing an empty theme intentionally
    # suppresses raw/unqualified events when the digest is unavailable.
    digest_theme = digest.get("primary_theme") if isinstance(digest.get("primary_theme"), dict) else {}
    observations = _market_observations(all_items, risk, events, primary_theme=digest_theme)
    digest_overview = digest.get("overview")
    if not digest_overview and digest.get("status") != "ready":
        digest_overview = "本輪公開市場證據不足，暫不形成判讀。"
    morning_analysis = _scoped_morning_analysis(
        all_items, market_scope, briefing_data_as_of, slot,
        snapshot.get("taiwan_market_statistics") if market_scope == "taiwan" else None,
        release_id=str(snapshot.get("release_id") or ""),
        snapshot_id=str(snapshot.get("snapshot_id") or snapshot.get("market_snapshot_id") or ""),
        market_sentiments=market_sentiments,
        source_errors=snapshot.get("errors") if isinstance(snapshot.get("errors"), list) else None,
    ) if market_scope else _morning_analysis(
        all_items,
        risk,
        digest.get("market_assessment") or {},
        [item for item in (digest.get("themes") or []) if isinstance(item, dict)],
        briefing_data_as_of,
        slot or "morning",
        snapshot.get("taiwan_market_statistics"),
        snapshot.get("markets") if isinstance(snapshot.get("markets"), dict) else None,
    )
    if market_scope:
        observations = _scoped_observations(morning_analysis)
        if briefing_data_as_of:
            for observation in observations:
                observation["data_as_of"] = str(briefing_data_as_of)
    from src.session_news import bind_session_news_identity

    session_news_summary = digest.get("session_news_summary")
    if not isinstance(session_news_summary, dict):
        session_news_summary = {
            "status": "unavailable",
            "selection_reason": "projection_missing",
            "slot": slot,
            "market_scope_key": market_scope or "global",
            "session_kind": "市場時段焦點",
            "headline": "資料不足，暫無可核實總結",
            "summary": "資料不足，暫無可核實總結。",
            "summary_sentences": ["資料不足，暫無可核實總結。"],
            "source": "",
            "source_url": "",
            "published_at": None,
            "story_id": "",
            "target_session_date": None,
            "reference_label": "資料不足",
            "quote_evidence": [],
        }
    session_news_summary = bind_session_news_identity(
        session_news_summary,
        snapshot.get("release_id"),
        snapshot.get("snapshot_id") or snapshot.get("market_snapshot_id"),
    )
    report_summary = session_news_summary.get("report_summary")
    if not isinstance(report_summary, dict):
        report_summary = {
            "schema_version": "report-summary-v1",
            "status": "unavailable",
            "text": "目前沒有可核實的新聞或行情，總結暫未生成。",
            "sentences": [],
            "fact_refs": [],
            "slot": slot,
            "market_scope_key": market_scope or "global",
            "release_id": str(snapshot.get("release_id") or ""),
            "snapshot_id": str(snapshot.get("snapshot_id") or snapshot.get("market_snapshot_id") or ""),
        }
    quality_gate = (
        morning_analysis.get("quality_gate")
        if isinstance(morning_analysis, dict) else None
    )
    if not isinstance(quality_gate, dict):
        quality_gate = {"passed": True, "critical_fields": [], "missing_fields": [],
                        "missing_ratio": 0, "reason": ""}
    preview_message, preview_gate = build_preview_message(preview_source, slot)
    if preview_gate["critical_fields"] and not preview_gate["passed"] and quality_gate.get("passed"):
        quality_gate = {
            **quality_gate, "passed": False,
            "missing_fields": preview_gate["missing_fields"],
            "reason": preview_gate["reason"],
        }
    # The header summary is one sentence by spec (#1299): quote/statistics
    # clauses lead and the single most important story may be its only
    # clause when no quote is usable.  It must not fail the quality gate
    # for being a single news sentence; missing critical quotes are gated
    # by the preview/morning-analysis gates above.
    return {
        "preview_message": preview_message,
        "quality_gate": quality_gate,
        "slot": slot,
        "session_news_summary": session_news_summary,
        "report_summary": report_summary,
        "title": SLOT_TITLES.get(slot or "", "即時市場儀表板"),
        "overview": digest_overview or (
            f"{lead.get('brief_title') or lead.get('title') or '市場資料狀態'}｜"
            f"{lead.get('summary') or lead.get('event') or '指定市場行情缺漏，不以其他市場替代'} "
            f"{lead.get('market_context') or lead.get('market_impact') or ''}"
        ),
        "assessment_summary": digest.get("assessment_summary", ""),
        "market_assessment": digest.get("market_assessment", {}),
        "morning_analysis": morning_analysis,
        "market_sentiments": market_sentiments,
        "market_card_projection": (
            morning_analysis.get("market_card_projection")
            if isinstance(morning_analysis, dict) and market_scope in {"taiwan", "us"} else None
        ),
        "summary_facts": _briefing_summary_facts(digest),
        "public_short_message": digest.get("public_short_message", ""),
        "public_summary_version": digest.get("public_summary_version", "public-summary-v2"),
        "public_summary_evidence_fields": digest.get("public_summary_evidence_fields", []),
        "public_summary_reason": digest.get("public_summary_reason", ""),
        "digest_status": digest.get("status", "suppressed"),
        "notification_eligible": bool(digest.get("notification_eligible", False)) and quality_gate["passed"],
        "notification_reason": (
            digest.get("notification_reason", "insufficient_evidence")
            if quality_gate["passed"] else f"quality_gate:{quality_gate['reason']}"
        ),
        "briefing_id": digest.get("briefing_id", ""),
        "notification_key": digest.get("notification_key", ""),
        "canonical_content_hash": digest.get("canonical_content_hash", ""),
        "canonical_hash_version": digest.get("canonical_hash_version", 1),
        "decision_fingerprint": digest.get("decision_fingerprint", ""),
        "evidence_fingerprint": digest.get("evidence_fingerprint", ""),
        "evidence_material": digest.get("evidence_material", {}),
        "themes": digest.get("themes", []),
        "primary_theme": digest.get("primary_theme"),
        "secondary_signals": digest.get("secondary_signals", []),
        "displayed_event_keys": digest.get("displayed_event_keys", []),
        "evidence": digest.get("evidence", []),
        "source_evidence": digest.get("source_evidence", []),
        "quote_evidence": digest.get("quote_evidence", []),
        "lookback_hours": digest.get("lookback_hours", 24),
        "as_of": digest.get("as_of"),
        "market_scope": market_scope,
        # Keep the canonical string scope next to the display-oriented legacy
        # field. Scheduled delivery uses the slot-bound scope, never a label
        # inferred from the public summary.
        "market_scope_key": digest.get("market_scope_key") or market_scope or "global",
        "market_projection_version": snapshot.get("market_projection_version"),
        "quote_gaps": digest.get("quote_gaps", []),
        "data_gap_status": digest.get("data_gap_status", "unknown"),
        "scheduled_report": digest.get("scheduled_report") is True,
        "markets": cards,
        "market_topics": market_topics,
        "dynamic_markets": dynamic_markets,
        "observations": observations,
        "intelligence": intelligence,
        "creator_release": creator_release,
        "paper_portfolio": paper_portfolio,
        "event_feedback": {
            "enabled": True,
            "events": feedback_events,
            "policy_update_allowed": False,
            "pii_included": False,
        },
        "reminder": "",
    }
