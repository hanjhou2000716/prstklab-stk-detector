"""Public risk indicators and holding-related news for the dashboard."""

from __future__ import annotations

import json
import math
import os
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

import requests

from src.news_feed_adapters import clean_feed_text, fetch_official_market_news
from src.news_freshness import NEWS_MAX_CALENDAR_DAYS, NEWS_MAX_TRADING_SESSIONS, qualify_market_news_date
from src.news_intelligence import NEWS_ELIGIBILITY_RULESET, build_news_intelligence, provider_registry
from src.taiwan_macro_fgi import FGIUnavailableError, calculate_taiwan_macro_fgi

CNN_FEAR_GREED_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
TAIFEX_VIX_INDEX_URL = "https://www.taifex.com.tw/cht/7/vixMinNew"
TAIFEX_VIX_DATA_URL = "https://www.taifex.com.tw/cht/7/getVixData?filesname={date}"
TAIFEX_VIX_QUOTE_URL = "https://mis.taifex.com.tw/futures/api/getQuoteListVIX"
ANUE_CATEGORY_URLS = {
    "taiwan": "https://news.cnyes.com/news/cat/tw_stock_news",
    "us": "https://news.cnyes.com/news/cat/us_stock",
}
YAHOO_NEWS_RSS_URLS = {
    "taiwan": "https://tw.stock.yahoo.com/rss?category=news",
    "us": "https://finance.yahoo.com/rss/2.0/headline?s=%5EGSPC,%5EIXIC,NVDA,TSM",
}
NEWS_RSS_QUERIES = {
    "taiwan": "台股 OR 台積電 OR 半導體",
    "us": "美股 OR Nasdaq OR Nvidia OR Federal Reserve",
}
NEWS_RSS_QUERY_LANES = {
    "taiwan": (
        "台股 加權指數 成交量 廣度",
        "台積電 OR 半導體 OR AI 供應鏈",
        "台灣 政策 OR 籌碼 OR 外資 投信",
    ),
    "us": (
        "Nasdaq OR S&P 500 OR SOX market driver",
        "Federal Reserve OR CPI OR payrolls OR Treasury yields",
        "semiconductor OR AI OR TSMC export controls",
        "oil OR shipping OR sanctions market impact",
    ),
}
NEWS_TERMS = {
    "taiwan": ("006208", "00685L", "2330", "台積電", "台股", "半導體"),
    "us": ("QQQM", "QLD", "TSM", "NVDA", "NVIDIA", "輝達", "美股", "那斯達克"),
}
# Canonical market-specific queries.  These assignments intentionally follow
# the legacy constants above so a historical encoding-corrupted checkout is
# repaired at import time without changing the public module API.
NEWS_RSS_QUERIES = {
    "taiwan": "\u53f0\u80a1 OR \u53f0\u7a4d\u96fb OR \u53f0\u6307 OR \u4e0a\u5e02\u516c\u53f8",
    "us": "Nasdaq OR \"S&P 500\" OR \"Federal Reserve\" OR Nvidia OR \"US stocks\"",
}
NEWS_TERMS = {
    "taiwan": (
        "006208", "00685L", "2330", "\u53f0\u80a1", "\u53f0\u7a4d\u96fb",
        "\u53f0\u6307", "\u52a0\u6b0a\u6307\u6578", "\u4e0a\u5e02",
    ),
    "us": (
        "QQQM", "QLD", "TSM", "NVDA", "NVIDIA", "Nasdaq", "S&P 500",
        "Federal Reserve", "Fed", "FOMC", "US stocks",
    ),
}
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PRStKInvestmentSystem/1.0)"}
NEWS_CACHE_MAX_AGE_MINUTES = int(os.getenv("NEWS_CACHE_MAX_AGE_MINUTES", "360"))
NEWS_INVENTORY_MAX_TRADING_SESSIONS = NEWS_MAX_TRADING_SESSIONS
NEWS_INVENTORY_MAX_CALENDAR_DAYS = NEWS_MAX_CALENDAR_DAYS
NEWS_INVENTORY_MAX_ITEMS = 50
_LAST_OFFICIAL_NEWS_HEALTH: dict[str, dict[str, Any]] = {}

# A provider can return a valid HTTP response containing the wrong regional
# feed.  These explicit Taiwan terms are used to keep the US news tab clean;
# broad topics such as gold or semiconductors are deliberately not blocked.
TAIWAN_NEWS_TERMS = (
    "\u53f0\u80a1", "\u53f0\u7a4d\u96fb", "\u6ac3\u8cb7", "\u52a0\u6b0a\u6307\u6578",
    "\u570b\u6cf0", "\u529b\u7a4d\u96fb", "\u53f0\u6307", "\u53f0\u7063\u80a1\u5e02",
    "0050", "006208", "00878", "2330.tw", "twse", "taiex", "tpex", "twii",
)

# Market routing is intentionally evidence-based rather than driven only by
# the provider's category.  A regional feed can return a shared shell or a
# headline from the other market, so both title and summary are classified
# before an item is cached or rendered.  Keep aliases in Unicode escapes: this
# module has historically been edited under mixed code pages and the escapes
# prevent a deployment from silently corrupting matching terms.
_TAIWAN_MARKET_TERMS = (
    "\u53f0\u80a1", "\u53f0\u7063\u80a1\u5e02", "\u53f0\u6e7e\u80a1\u5e02", "\u53f0\u7a4d\u96fb",
    "\u53f0\u79ef\u7535", "\u53f0\u6307", "\u52a0\u6b0a\u6307\u6578", "\u52a0\u6743\u6307\u6570",
    "\u6ac3\u8cb7", "\u67dc\u8cb7", "\u4e0a\u6ac3", "\u4e0a\u67dc", "twse", "tpex", "taiex", "twii",
    "taiwan", "\u53f0\u7063", "\u53f0\u6e7e", "\u8cf4\u6e05\u5fb7", "\u8d56\u6e05\u5fb7", "lai ching-te",
    "0050", "006208", "00878", "2330.tw", "\u806f\u767c\u79d1", "\u8054\u53d1\u79d1",
)
_US_MARKET_TERMS = (
    "\u7f8e\u80a1", "\u7f8e\u570b", "\u7f8e\u56fd", "us stocks", "u.s. stocks", "nasdaq", "s&p 500",
    "sp500", "s&p500", "dow jones", "\u8cbb\u534a", "\u8d39\u534a", "sox", "nyse", "sec",
    "federal reserve", "fed", "fomc", "bls", "cpi", "pce", "\u806f\u6e96\u6703", "\u8054\u51c6\u4f1a",
    "\u767d\u5bae", "white house", "\u5ddd\u666e", "\u5ddd\u666e", "trump", "donald trump",
    "\u7279\u6717\u666e", "\u7279\u6717\u666e", "bessent", "nvidia", "nvda", "amd", "apple",
    "microsoft", "amazon", "meta", "alphabet", "tsm", "nasdaq-100",
)
_GLOBAL_EVENT_TERMS = (
    "\u4f0a\u6717", "iran", "\u4ee5\u8272\u5217", "israel", "\u6230\u722d", "\u6218\u4e89", "war", "\u505c\u706b",
    "ceasefire", "\u5236\u88c1", "sanctions", "\u8377\u59c6\u8332", "hormuz", "\u822a\u904b", "shipping",
    "\u539f\u6cb9", "\u77f3\u6cb9", "oil", "brent", "wti", "\u9ec3\u91d1", "\u9ec4\u91d1", "gold",
    "earthquake", "\u5730\u9707", "tsunami", "\u9ed1\u5929\u9d5d", "\u91cd\u5927\u707d\u5bb3",
)

# These terms are deliberately bounded to public event vocabulary.  They are
# used only to explain why a headline is relevant to this release; they never
# change market routing, event severity, or the official-source gates.
_OFFICIAL_EVENT_CONTEXT_TERMS = _GLOBAL_EVENT_TERMS + (
    "fed", "fomc", "cpi", "pce", "ecb", "eia", "sec", "tariff",
    "export control", "semiconductor", "ai", "taiex", "tpex", "twse",
    "taifex", "mops", "聯準會", "聯準會", "關稅", "出口管制", "半導體",
)


def _news_text(story: dict[str, str]) -> str:
    """Build a normalized haystack for deterministic market classification."""
    fields = (
        story.get("title", ""), story.get("summary", ""),
        story.get("description", ""), story.get("source", ""), story.get("url", ""),
    )
    text = " ".join(str(value) for value in fields if value)
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).casefold()).strip()


def _term_matches(text: str, terms: tuple[str, ...]) -> list[str]:
    return [term for term in terms if term.casefold() in text]


def classify_news_market(story: dict[str, str]) -> dict[str, Any]:
    """Return market scope and matched evidence for a news story.

    ``global`` and ``cross_market`` stories may legitimately appear in both
    regional tabs.  A story with only US evidence is never allowed into the
    Taiwan tab (and vice versa); an unclassified story is retained only as a
    disclosed fallback so an outage cannot be mistaken for a regional match.
    """
    text = _news_text(story)
    taiwan = _term_matches(text, _TAIWAN_MARKET_TERMS)
    us = _term_matches(text, _US_MARKET_TERMS)
    global_terms = _term_matches(text, _GLOBAL_EVENT_TERMS)
    if taiwan and us:
        scope = "cross_market"
    elif taiwan:
        scope = "taiwan"
    elif us:
        scope = "us"
    elif global_terms:
        scope = "global"
    else:
        scope = "unclassified"
    return {
        "market_scope": scope,
        "taiwan_matches": taiwan,
        "us_matches": us,
        "global_matches": global_terms,
        "classification_status": "matched" if scope != "unclassified" else "unclassified",
        "routing_evidence": {
            "title_summary_scanned": True,
            "matched_term_count": len(taiwan) + len(us) + len(global_terms),
            "source_market_hint": story.get("market") or story.get("category"),
        },
    }


def _news_cache_path() -> Path | None:
    """Return the optional durable cache path configured by a workflow."""
    value = os.getenv("NEWS_CACHE_PATH", "").strip()
    return Path(value) if value else None


def _load_news_cache() -> dict[str, Any]:
    path = _news_cache_path()
    if path is None or not path.exists():
        return {"schema": 1, "markets": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {"schema": 1, "markets": {}}
    except (OSError, json.JSONDecodeError):
        return {"schema": 1, "markets": {}}


def _save_news_cache(cache: dict[str, Any]) -> None:
    path = _news_cache_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        # News delivery must never fail merely because the optional cache is read-only.
        return


def _parse_news_time(value: Any) -> datetime | None:
    """Parse a release/news timestamp without making a naive time local."""
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC)


def _inventory_age(
    published_at: Any, market: str, now: datetime | None = None,
) -> int | None:
    """Compatibility wrapper for the shared current/inventory age gate."""
    result = qualify_market_news_date(published_at, market, now)
    return result.get("trading_sessions") if result.get("eligible") else None


def _us_inventory_age(published_at: Any, now: datetime | None = None) -> int | None:
    """Backward-compatible NYSE inventory age helper."""
    return _inventory_age(published_at, "us", now)


def _story_identity(story: dict[str, Any]) -> tuple[str, ...]:
    """Return stable identities used to merge current and inventory lanes."""
    return tuple(
        value for value in (
            str(story.get("event_cluster_key") or "").strip(),
            str(story.get("dedupe_key") or "").strip(),
            str(story.get("canonical_url") or story.get("url") or "").strip(),
        ) if value
    )


def _inventory_candidates(
    cache: dict[str, Any], market: str, now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Load only recent candidates; the public gate is reapplied downstream."""
    entry = (cache.get("markets") or {}).get(market)
    if not isinstance(entry, dict):
        return []
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    rows: list[Any] = []
    eligible_inventory = entry.get("eligible_inventory")
    if isinstance(eligible_inventory, list):
        rows.extend(eligible_inventory)
    # Schema-1 cache is migration input only.  It is never trusted as public
    # inventory until the current gate accepts it again.
    legacy_rows = entry.get("stories")
    if isinstance(legacy_rows, list):
        rows.extend(legacy_rows)
    checked_at = now or datetime.now(UTC)
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        published = _parse_news_time(item.get("published_at"))
        age = _inventory_age(published, market, checked_at)
        if published is None or age is None:
            continue
        identity = _story_identity(item)
        fallback_identity = str(item.get("story_id") or "").strip()
        identity_set = set(identity) or ({fallback_identity} if fallback_identity else set())
        if not identity_set or identity_set & seen:
            continue
        seen.update(identity_set)
        item["selection_lane"] = "inventory"
        item["inventory_used"] = True
        item["inventory_age_trading_sessions"] = age
        item["inventory_saved_at"] = item.get("inventory_saved_at") or entry.get("inventory_saved_at")
        item["eligibility_ruleset"] = NEWS_ELIGIBILITY_RULESET
        candidates.append(item)
    return candidates


def _update_news_inventory(
    cache: dict[str, Any], market: str, eligible_stories: Iterable[dict[str, Any]],
    checked_at: str, now: datetime | None = None,
) -> None:
    """Persist only gate-approved canonical stories with original timestamps."""
    cache["schema"] = max(2, int(cache.get("schema") or 1))
    markets = cache.setdefault("markets", {})
    entry = markets.setdefault(market, {})
    existing = entry.get("eligible_inventory") if isinstance(entry, dict) else None
    rows = [dict(row) for row in existing if isinstance(row, dict)] if isinstance(existing, list) else []
    merged: dict[str, dict[str, Any]] = {}

    def merge_key(row: dict[str, Any]) -> str:
        identities = set(_story_identity(row))
        for existing_key, existing_row in merged.items():
            if identities & set(_story_identity(existing_row)):
                return existing_key
        return next(iter(identities), str(row.get("story_id") or "").strip())

    for row in rows:
        key = merge_key(row)
        if key:
            merged[key] = row
    for story in eligible_stories:
        if not isinstance(story, dict) or story.get("public_news_eligible") is not True:
            continue
        if not _parse_news_time(story.get("published_at")):
            continue
        if not _story_identity(story):
            continue
        row = dict(story)
        row["selection_lane"] = "inventory"
        row["inventory_used"] = True
        row["inventory_saved_at"] = row.get("inventory_saved_at") or checked_at
        row["eligibility_ruleset"] = NEWS_ELIGIBILITY_RULESET
        key = merge_key(row)
        if key:
            # Preserve source publication time; saved_at only records the
            # first time this story entered the accepted inventory.
            previous = merged.get(key)
            if previous and previous.get("published_at"):
                row["published_at"] = previous["published_at"]
                row["inventory_saved_at"] = previous.get("inventory_saved_at") or row["inventory_saved_at"]
            merged[key] = row
    current_time = now or datetime.now(UTC)
    retained: list[dict[str, Any]] = []
    for row in merged.values():
        age = _inventory_age(row.get("published_at"), market, current_time)
        if age is None:
            continue
        row["inventory_age_trading_sessions"] = age
        retained.append(row)
    retained.sort(key=lambda item: (str(item.get("published_at") or ""), str(item.get("story_id") or "")), reverse=True)
    if not isinstance(entry, dict):
        entry = {}
        markets[market] = entry
    entry["eligible_inventory"] = retained[:NEWS_INVENTORY_MAX_ITEMS]
    entry["inventory_saved_at"] = checked_at


def _recent_cached_stories(cache: dict[str, Any], market: str) -> list[dict[str, Any]]:
    entry = (cache.get("markets") or {}).get(market)
    if not isinstance(entry, dict) or not isinstance(entry.get("stories"), list):
        return []
    try:
        fetched_at = datetime.fromisoformat(str(entry.get("fetched_at", "")))
        if datetime.now().astimezone() - fetched_at.astimezone() > timedelta(minutes=NEWS_CACHE_MAX_AGE_MINUTES):
            return []
    except (TypeError, ValueError):
        return []
    return [dict(item, stale_used=True) for item in entry["stories"] if isinstance(item, dict)]


def sentiment_label(score: float | None) -> str:
    """Classify the fixed 0–100 fear/greed scale without an action recommendation."""
    if score is None:
        return "資料暫時無法取得"
    if score < 10:
        return "極度恐慌"
    if score < 25:
        return "恐慌"
    if score <= 50:
        return "中立／偏恐慌"
    if score <= 75:
        return "貪婪"
    return "極度貪婪"


def vix_stage(value: float | None, percentile: float | None = None) -> str:
    """Classify volatility separately from the fear/greed sentiment score."""
    if value is None and percentile is None:
        return "波動階段暫時無法取得"
    if percentile is None:
        assert value is not None
        number = float(value)
        if number < 12:
            return "極度樂觀"
        if number < 16:
            return "樂觀"
        if number < 22:
            return "中立"
        if number < 30:
            return "恐慌"
        return "極度恐慌"
    if percentile <= 10:
        return "極度樂觀"
    if percentile <= 30:
        return "樂觀"
    if percentile <= 70:
        return "中立"
    if percentile <= 90:
        return "恐慌"
    return "極度恐慌"


def _latest_close(symbol: str) -> dict[str, Any]:
    """Fetch the latest public close for a volatility index."""
    import yfinance as yf

    history = yf.download(
        symbol, period="1y", interval="1d", auto_adjust=False,
        progress=False, threads=False,
    )
    close = history["Close"]
    if getattr(close, "ndim", 1) > 1:
        close = close.iloc[:, 0]
    close = close.dropna()
    if close.empty:
        raise ValueError("沒有可用的收盤資料。")
    current = float(close.iloc[-1])
    previous = float(close.iloc[-2]) if len(close) >= 2 else None
    if previous in (None, 0):
        change_percent = None
    else:
        assert previous is not None
        change_percent = round((current / previous - 1) * 100, 2)
    window = close.tail(252)
    percentile = round(float((window <= current).sum() / len(window) * 100), 1) if len(window) else None
    return {
        "value": round(current, 2),
        "change_percent": change_percent,
        "percentile": percentile,
        "stage": vix_stage(current, percentile),
        "date": close.index[-1].date().isoformat(),
        "source_label": "Yahoo Finance",
        "fetched_at": datetime.now().astimezone().isoformat(),
        "history_points": int(len(window)),
        "percentile_as_of": close.index[-1].date().isoformat(),
        "percentile_status": "available" if percentile is not None else "unavailable",
        "stage_basis": "historical_percentile" if percentile is not None else "absolute_level_fallback",
        "freshness_state": "daily_close",
    }


def _parse_taifex_vix_file(content: bytes) -> dict[str, Any]:
    """Read the final intraday observation from a TAIFEX VIX download."""
    text = content.decode("big5", errors="replace")
    for line in reversed(text.splitlines()):
        fields = line.split()
        if len(fields) < 3 or not re.fullmatch(r"\d{8}", fields[0]):
            continue
        try:
            value = float(fields[-1])
        except ValueError:
            continue
        # TAIFEX can publish a zero/negative placeholder while the session is
        # not available.  It is not a Taiwan VIX observation and must never
        # reach the risk model as a real value.
        if not math.isfinite(value) or value <= 0:
            continue
        return {
            "value": round(value, 2),
            "date": datetime.strptime(fields[0], "%Y%m%d").date().isoformat(),
            "source_label": "臺灣期貨交易所",
            "percentile": None,
            "stage": vix_stage(value),
            "fetched_at": datetime.now().astimezone().isoformat(),
            "history_points": 0,
            "percentile_as_of": None,
            "percentile_status": "unavailable",
            "stage_basis": "absolute_level_fallback",
            "freshness_state": "daily_close",
        }
    raise ValueError("臺指波動率檔案沒有可用數值。")


def fetch_taifex_vix() -> dict[str, Any]:
    """Use TAIFEX's public VIX download as a fallback for ``^VIXTWN``."""
    index = requests.get(TAIFEX_VIX_INDEX_URL, headers=HEADERS, timeout=15)
    index.raise_for_status()
    dates = list(dict.fromkeys(re.findall(r"getVixData\?filesname=(\d{8})", index.text)))
    if not dates:
        raise ValueError("期交所未提供可下載的臺指波動率檔案。")

    def download(date: str) -> dict[str, Any]:
        response = requests.get(TAIFEX_VIX_DATA_URL.format(date=date), headers=HEADERS, timeout=15)
        response.raise_for_status()
        return _parse_taifex_vix_file(response.content)

    latest = download(dates[0])
    if len(dates) > 1:
        previous = download(dates[1])
        latest["previous_value"] = previous["value"]
        latest["previous_date"] = previous["date"]
        latest["change_percent"] = (
            None if previous["value"] == 0 else round((latest["value"] / previous["value"] - 1) * 100, 2)
        )
    else:
        latest["previous_value"] = None
        latest["previous_date"] = None
        latest["change_percent"] = None
    return latest


def fetch_taifex_vix_quote() -> dict[str, Any]:
    """Fetch current Taiwan VIX from TAIFEX's official MIS quote endpoint.

    TAIFEX's former download page no longer exposes stable file links. This
    endpoint is the public data source used by its volatility quote page and
    provides the latest index, reference price, and quote date.
    """
    response = requests.post(
        TAIFEX_VIX_QUOTE_URL,
        json={"SortColumn": "", "AscDesc": "A"},
        headers=HEADERS,
        timeout=15,
    )
    response.raise_for_status()
    quotes = response.json().get("RtData", {}).get("QuoteList", [])
    if not quotes:
        raise ValueError("TAIFEX did not return a Taiwan VIX quote.")

    quote = next((item for item in quotes if item.get("SymbolID") == "TAIWANVIX"), quotes[0])
    try:
        live_value = float(quote.get("CLastPrice"))
    except (TypeError, ValueError):
        live_value = None
    try:
        reference = float(quote.get("CRefPrice"))
    except (TypeError, ValueError):
        reference = None
    if not live_value or not math.isfinite(live_value) or live_value <= 0:
        # During pre-open/closed sessions TAIFEX uses CLastPrice=0 (and may
        # expose a valid prior reference).  Show the reference explicitly as
        # a recent reference; never manufacture -100% intraday movement.
        if reference is None or not math.isfinite(reference) or reference <= 0:
            raise ValueError("TAIFEX Taiwan VIX live value is unavailable.")
        value = reference
        freshness_state = "recent_reference"
        change_percent = None
        value_status = "recent_reference"
    else:
        value = live_value
        freshness_state = "intraday"
        change_percent = (
            None if reference is None or not math.isfinite(reference) or reference <= 0
            else round((value / reference - 1) * 100, 2)
        )
        value_status = "live"
    try:
        quote_date = datetime.strptime(str(quote["CDate"]), "%Y%m%d").date().isoformat()
    except (KeyError, TypeError, ValueError):
        quote_date = None
    change_basis = "reference_price" if change_percent is not None else None
    if change_percent is None:
        # The MIS endpoint can expose a value with no usable reference:
        # pre-open it only carries the prior close, and intraday the
        # reference can be missing.  Either way the card showed "—".
        # The official daily download carries the last two closes, so
        # compute the change against the previous close directly.
        # Note the download's latest close is the last-1-minute average
        # (e.g. 36.74 on 2026-12-21) while the MIS reference is the last
        # price (36.73); requiring an exact match dropped the change.
        try:
            history = fetch_taifex_vix()
        except Exception:
            history = None
        if isinstance(history, dict):
            try:
                history_value = float(history.get("value") or 0)
            except (TypeError, ValueError):
                history_value = 0.0
            try:
                previous_value = float(history.get("previous_value") or 0)
            except (TypeError, ValueError):
                previous_value = 0.0
            history_date = str(history.get("date") or "")
            if value_status == "recent_reference":
                # Displayed value is the prior close; compare it with the
                # day before, but only when the download's latest close is
                # the same observation (within rounding/averaging noise).
                if (
                    previous_value > 0
                    and history_value > 0
                    and abs(history_value / value - 1) <= 0.005
                ):
                    change_percent = round((value / previous_value - 1) * 100, 2)
                    change_basis = "official_daily_download"
                elif (
                    history.get("change_percent") is not None
                    and history_value > 0
                    and abs(history_value / value - 1) <= 0.005
                ):
                    change_percent = history["change_percent"]
                    change_basis = "official_daily_download"
            elif history_value > 0 and (not quote_date or history_date < quote_date):
                # Live value without a reference: the download's latest
                # close is the previous trading day's close.
                change_percent = round((value / history_value - 1) * 100, 2)
                change_basis = "official_daily_download"
            elif previous_value > 0 and history_date == quote_date:
                change_percent = round((value / previous_value - 1) * 100, 2)
                change_basis = "official_daily_download"
    return {
        "value": round(value, 2),
        "date": quote_date,
        "change_percent": change_percent,
        "change_basis": change_basis,
        # The official live endpoint does not publish enough history to compute
        # a percentile. Keep this explicit rather than manufacturing one.
        "percentile": None,
        "stage": vix_stage(value),
        "source_label": "TAIFEX",
        "source_url": "https://mis.taifex.com.tw/futures/VolatilityQuotes/",
        "fetched_at": datetime.now().astimezone().isoformat(),
        "history_points": 0,
        "percentile_as_of": None,
        "percentile_status": "unavailable",
        "stage_basis": "absolute_level_fallback",
        "freshness_state": freshness_state,
        "value_status": value_status,
        "live_value": round(live_value, 2) if live_value is not None and math.isfinite(live_value) else None,
        "reference_value": round(reference, 2) if reference is not None and math.isfinite(reference) else None,
    }


def fetch_cnn_fear_greed() -> dict[str, Any]:
    """Fetch CNN's public Fear & Greed reading; never return a cached value."""
    response = requests.get(CNN_FEAR_GREED_URL, headers=HEADERS, timeout=15)
    response.raise_for_status()
    payload = response.json()["fear_and_greed"]
    score = round(float(payload["score"]), 1)
    return {
        "score": score,
        "label": sentiment_label(score),
        "source_label": "CNN Fear & Greed",
        "source_url": "https://www.cnn.com/markets/fear-and-greed",
        "updated_at": payload.get("timestamp"),
    }


def _market_risk(
    label: str,
    vix_symbol: str,
    sentiment: dict[str, Any] | None = None,
    fallback: Any | None = None,
) -> dict[str, Any]:
    """Build a transparent market risk card from fresh public indicators."""
    result: dict[str, Any] = {"label": label, "sentiment": sentiment, "vix": None, "errors": []}
    try:
        result["vix"] = _latest_close(vix_symbol)
    except Exception:
        try:
            result["vix"] = fallback() if fallback else None
        except Exception:
            result["vix"] = None
        if result["vix"] is None:
            result["errors"].append("波動率資料暫時無法取得")
    if sentiment is None:
        result["summary"] = "波動率觀察"
    else:
        historical_only = str(sentiment.get("calculation_state") or "").strip().lower() in {
            "backup_history", "stale_last_good", "stale",
        }
        result["sentiment_signal_eligible"] = not historical_only
        result["summary"] = (
            f"情緒：{sentiment['label']}（歷史備援，僅供參考）"
            if historical_only else f"情緒：{sentiment['label']}"
        )
    return result


def build_risk_snapshot() -> dict[str, Any]:
    """Collect fresh risk data. A failed provider is explicitly disclosed."""
    try:
        us_sentiment = fetch_cnn_fear_greed()
    except Exception:
        us_sentiment = {
            "score": None,
            "label": "資料暫時無法取得",
            "source_label": "CNN Fear & Greed",
            "source_url": "https://www.cnn.com/markets/fear-and-greed",
            "updated_at": None,
        }
    us = _market_risk("美股", "^VIX", us_sentiment)
    try:
        fgi_cache = os.getenv("TAIWAN_FGI_CACHE_PATH")
        taiwan_sentiment = calculate_taiwan_macro_fgi(cache_path=fgi_cache) if fgi_cache else calculate_taiwan_macro_fgi()
    except FGIUnavailableError as exc:
        # Never substitute an old score. The Mini App will say explicitly that
        # this particular public source could not be refreshed.
        taiwan_sentiment = {
            "score": None,
            "label": "資料暫時無法取得",
            "source_label": "TAIEX Macro FGI",
            "date": None,
            "index_level": None,
            "sub_scores": {},
            "component_health": exc.component_health,
            "stale_components": [],
            "data_quality": "unavailable",
            "calculation_state": "unavailable",
        }
    except Exception as exc:
        taiwan_sentiment = {
            "score": None,
            "label": "資料暫時無法取得",
            "source_label": "TAIEX Macro FGI",
            "date": None,
            "index_level": None,
            "sub_scores": {},
            "component_health": {"model": {"status": "failed", "error_type": type(exc).__name__}},
            "stale_components": [],
            "data_quality": "unavailable",
            "calculation_state": "unavailable",
        }
    def _taiwan_vix_fallback() -> dict[str, Any]:
        # MIS quote first; when it times out / has no value, the official
        # daily download still carries the last close. Yahoo ^VIXTWN alone
        # left the Taiwan VIX card at "—" on 2026-12-20.
        try:
            return fetch_taifex_vix_quote()
        except Exception:
            return fetch_taifex_vix()

    taiwan = _market_risk("台股", "^VIXTWN", taiwan_sentiment, fallback=_taiwan_vix_fallback)
    if us_sentiment["score"] is None:
        us["errors"].append("美股情緒資料暫時無法取得")
    if taiwan_sentiment["score"] is None:
        taiwan["errors"].append("台股 Macro FGI 資料暫時無法取得")
    return {
        "notice": "情緒與波動率僅供市場風險觀察，不構成投資建議。",
        "taiwan": taiwan,
        "us": us,
    }


def _news_from_html(html: str, market: str, limit: int = 5) -> list[dict[str, Any]]:
    """Extract holding-related headlines, falling back to disclosed market focus."""
    from bs4 import BeautifulSoup

    terms = tuple(term.lower() for term in NEWS_TERMS[market])
    soup = BeautifulSoup(html, "html.parser")
    related: list[dict[str, str]] = []
    market_focus: list[dict[str, str]] = []
    seen: set[str] = set()
    for link in soup.select('a[href^="/news/id/"]'):
        href = str(link.get("href", ""))
        title = " ".join(link.stripped_strings)
        url = urljoin("https://news.cnyes.com", href)
        parsed = urlsplit(url)
        if (not title or href in seen or parsed.scheme != "https"
                or parsed.hostname != "news.cnyes.com"
                or not re.fullmatch(r"/news/id/\d+/?", parsed.path)):
            continue
        seen.add(href)
        story = {"title": title, "url": url, "provider": "anue", "source": "鉅亨網"}
        if any(term in title.lower() for term in terms):
            related.append({**story, "source": "鉅亨網｜持股關聯", "relevance": "holding"})
        else:
            market_focus.append({**story, "source": "鉅亨網｜市場焦點", "relevance": "market"})
        if len(related) >= limit:
            break
    if related:
        return related[:limit] + market_focus[: max(0, limit - len(related))]
    return market_focus[:limit]


def _cnyes_article_fields(html: str, fallback: dict[str, Any]) -> dict[str, Any]:
    """Read publication facts from structured article metadata or HTML time tags."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    structured: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            structured.append(value)
            for nested in value.values():
                walk(nested)
        elif isinstance(value, list):
            for nested in value:
                walk(nested)

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            walk(json.loads(script.string or script.get_text()))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue

    def node_attribute(name: str, attribute: str, value: str) -> str | None:
        node: Any = soup.find(name, attrs={attribute: value})
        raw = node.get("content") if node else None
        return str(raw) if raw not in (None, "") else None

    article = next((item for item in structured if item.get("datePublished")), {})
    time_node: Any = soup.find("time", attrs={"datetime": True})
    time_value = time_node.get("datetime") if time_node else None
    published = (
        article.get("datePublished")
        or node_attribute("meta", "property", "article:published_time")
        or node_attribute("meta", "itemprop", "datePublished")
        or time_value
    )
    heading = soup.find("h1")
    title = (
        article.get("headline")
        or node_attribute("meta", "property", "og:title")
        or (heading.get_text(" ", strip=True) if heading else "")
        or fallback.get("title")
    )
    description = (
        article.get("description")
        or node_attribute("meta", "property", "og:description")
        or node_attribute("meta", "name", "description")
        or ""
    )
    canonical_node: Any = soup.find("link", rel="canonical")
    canonical = urljoin(str(fallback.get("url") or ""), str(canonical_node.get("href") or "")) if canonical_node else str(fallback.get("url") or "")
    canonical_parts = urlsplit(canonical)
    if canonical_parts.scheme != "https" or canonical_parts.hostname != "news.cnyes.com" or not re.fullmatch(r"/news/id/\d+/?", canonical_parts.path):
        canonical = str(fallback.get("url") or "")
    else:
        canonical = urlunsplit((canonical_parts.scheme, canonical_parts.netloc, canonical_parts.path.rstrip("/"), "", ""))
    summary = " ".join(BeautifulSoup(str(description), "html.parser").stripped_strings)[:1200]
    return {
        **fallback,
        "title": " ".join(str(title or "").split())[:300],
        "summary": summary,
        "published_at": _rss_published_at(published),
        "url": canonical,
        "canonical_url": canonical,
        "provider": "anue",
    }


def _enrich_cnyes_candidates(
    candidates: list[dict[str, Any]], *, deadline: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve up to five missing dates using at most two concurrent requests."""
    eligible: list[tuple[int, dict[str, Any]]] = []
    seen: set[str] = set()
    for index, candidate in enumerate(candidates):
        url = str(candidate.get("url") or "")
        if candidate.get("published_at") or not url or url in seen:
            continue
        seen.add(url)
        eligible.append((index, candidate))
        if len(eligible) == 5:
            break
    diagnostics: dict[str, Any] = {"attempted": len(eligible), "enriched": 0, "failed": 0, "timed_out": 0, "reasons": {}}
    if not eligible:
        return candidates, diagnostics

    def fetch_one(candidate: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout"
        try:
            response = requests.get(str(candidate["url"]), headers=HEADERS, timeout=min(8.0, remaining))
            response.raise_for_status()
            story = _cnyes_article_fields(response.text, candidate)
            return (story, None) if story.get("published_at") else (None, "missing_published_at")
        except requests.Timeout:
            return None, "timeout"
        except requests.HTTPError:
            return None, "http_error"
        except Exception:
            return None, "parse_or_request_error"

    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="anue-article")
    futures = {executor.submit(fetch_one, candidate): (index, candidate) for index, candidate in eligible}
    enriched: dict[int, dict[str, Any]] = {}
    try:
        remaining = max(0.0, deadline - time.monotonic())
        for future in as_completed(futures, timeout=remaining):
            index, _candidate = futures[future]
            try:
                story, reason = future.result()
            except Exception:
                story, reason = None, "parse_or_request_error"
            if story:
                enriched[index] = story
                diagnostics["enriched"] += 1
            else:
                diagnostics["failed"] += 1
                if reason == "timeout":
                    diagnostics["timed_out"] += 1
                reasons = diagnostics["reasons"]
                reasons[reason or "unknown"] = int(reasons.get(reason or "unknown", 0)) + 1
    except FuturesTimeoutError:
        pending = [future for future in futures if not future.done()]
        diagnostics["failed"] += len(pending)
        diagnostics["timed_out"] += len(pending)
        diagnostics["reasons"]["timeout"] = int(diagnostics["reasons"].get("timeout", 0)) + len(pending)
        for future in pending:
            future.cancel()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return [enriched.get(index, candidate) for index, candidate in enumerate(candidates)], diagnostics


def fetch_market_news(market: str) -> list[dict[str, Any]]:
    """Fetch an additive official/market/discovery news pool.

    Official feeds are retained as first-party evidence, but no longer
    short-circuit Anue, Yahoo Finance, or Google discovery. Each provider is
    isolated so an outage cannot erase otherwise relevant stories.
    """
    global _LAST_OFFICIAL_NEWS_HEALTH
    official = fetch_official_market_news(market)
    stories: list[dict[str, Any]] = list(official.get("stories") or [])
    health = list(official.get("source_health") or [])
    errors = list(official.get("errors") or [])
    for provider in ("anue", "yahoo_finance", "google_news"):
        source_url = (
            ANUE_CATEGORY_URLS[market] if provider == "anue"
            else YAHOO_NEWS_RSS_URLS[market] if provider == "yahoo_finance"
            else _market_news_rss_url(market)
        )
        source_urls = _market_news_rss_urls(market) if provider == "google_news" else [source_url]
        found_all: list[dict[str, Any]] = []
        failed_urls = 0
        provider_deadline = time.monotonic() + 15.0
        enrichment = {"attempted": 0, "enriched": 0, "failed": 0, "timed_out": 0, "reasons": {}}
        provider_diagnostic: dict[str, Any] = {}
        try:
            for candidate_url in source_urls:
                try:
                    remaining = provider_deadline - time.monotonic()
                    if provider == "anue" and remaining <= 0:
                        raise requests.Timeout("provider budget exhausted")
                    request_timeout = min(15.0, remaining) if provider == "anue" else 15
                    response = requests.get(candidate_url, headers=HEADERS, timeout=request_timeout)
                    response.raise_for_status()
                    if provider == "anue":
                        found = _news_from_html(response.text, market, limit=10)
                        found, enrichment = _enrich_cnyes_candidates(found, deadline=provider_deadline)
                    elif provider == "yahoo_finance":
                        found = _news_from_yahoo_rss(response.text, market, limit=10)
                    else:
                        found = _news_from_rss(response.text, market, limit=10)
                    found_all.extend(found)
                except Exception as exc:
                    failed_urls += 1
                    status_code = getattr(getattr(exc, "response", None), "status_code", None)
                    error_kind = "timeout" if isinstance(exc, requests.Timeout) else "http_error" if status_code else "request_or_parse_error"
                    errors.append({"provider": provider, "stage": "category_fetch", "error": error_kind, "http_status": status_code})
                    provider_diagnostic = {"error_stage": "category_fetch", "http_status": status_code, "data_gap": error_kind}
            found = list({
                str(item.get("url") or item.get("title")): item
                for item in found_all
                if isinstance(item, dict)
            }.values())
            for story in found:
                # Keep provider identity on every discovery story so the
                # post-filter funnel can distinguish accepted from rejected
                # items without guessing from display labels or URLs.
                story.setdefault("provider", provider)
            stories.extend(found)
            status = "failed" if not found and failed_urls == len(source_urls) else "healthy" if found else "no_event"
            health.append({"provider": provider, "status": status,
                           "source_url": source_url, "item_count": len(found),
                           "article_date_enrichment": enrichment,
                           **provider_diagnostic,
                           "checked_at": datetime.now(UTC).isoformat(), "market": market,
                           "source_tier": "discovery" if provider == "google_news" else "market"})
        except Exception as exc:
            health.append({"provider": provider, "status": "failed", "source_url": source_url,
                           "item_count": 0, "checked_at": datetime.now(UTC).isoformat(),
                           "error_stage": "provider_scan", "data_gap": "request_or_parse_error",
                           "market": market, "source_tier": "discovery" if provider == "google_news" else "market"})
            errors.append({"provider": provider, "error": type(exc).__name__})
    _LAST_OFFICIAL_NEWS_HEALTH[market] = {"source_health": health, "errors": errors}
    # Keep the complete bounded provider pool.  Each adapter already caps its
    # own response, and a second global slice could silently drop later
    # providers (for example Google/SEC) before normalization and ranking.
    return stories


def _market_news_rss_url(market: str, query: str | None = None) -> str:
    """Build a market-specific Google News RSS discovery URL.

    This is a discovery fallback only.  It is deliberately queried with a
    different vocabulary for each tab so a provider returning a shared HTML
    shell cannot make Taiwan and US panels display the same stories.
    """
    if market == "us":
        params = {
            "q": query or NEWS_RSS_QUERIES["us"],
            "hl": "en-US",
            "gl": "US",
            "ceid": "US:en",
        }
    else:
        params = {
            "q": query or NEWS_RSS_QUERIES[market],
            "hl": "zh-TW",
            "gl": "TW",
            "ceid": "TW:zh-Hant",
        }
    return "https://news.google.com/rss/search?" + urlencode(params)


def _market_news_rss_urls(market: str) -> list[str]:
    """Build bounded topic-lane discovery URLs for candidate collection."""
    lanes = NEWS_RSS_QUERY_LANES.get(market) or (NEWS_RSS_QUERIES[market],)
    return [
        _market_news_rss_url(market, query=query)
        for query in lanes
    ]


def _rss_published_at(value: Any) -> str | None:
    """Normalize RSS publication timestamps for fallback-news freshness gates."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _news_from_rss(xml: str, market: str, limit: int = 5) -> list[dict[str, Any]]:
    """Extract a bounded list of market-specific Google News RSS stories."""
    root = ElementTree.fromstring(xml)
    stories: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        if not title or not url or url in seen:
            continue
        seen.add(url)
        published_at = _rss_published_at(
            item.findtext("pubDate")
            or item.findtext("{http://purl.org/dc/elements/1.1/}date")
            or item.findtext("{*}published")
            or item.findtext("{*}updated")
        )
        stories.append({
            "title": title,
            "url": url,
            "summary": clean_feed_text(
                item.findtext("description")
                or item.findtext("{*}summary")
                or item.findtext("{*}content")
                or item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
            ),
            "source": "Google News｜台股線索" if market == "taiwan" else "Google News｜美股線索",
            "provider": "google_news",
            "source_tier": "discovery",
            "authority_tier": "discovery",
            "market": market,
            "relevance": "market",
            "published_at": published_at,
        })
        if len(stories) >= limit:
            break
    return stories


def _news_from_yahoo_rss(xml: str, market: str, limit: int = 10) -> list[dict[str, Any]]:
    """Parse Yahoo Finance's structured RSS as a market-tier source."""
    stories = _news_from_rss(xml, market, limit=limit)
    for story in stories:
        story["source"] = "Yahoo Taiwan Finance" if market == "taiwan" else "Yahoo Finance"
        story["source_tier"] = "market"
        story["authority_tier"] = "market"
        story["provider"] = "yahoo_finance"
    return stories


def fetch_market_news_fallback(market: str) -> list[dict[str, Any]]:
    """Fetch bounded topic lanes when the primary feeds are sparse/colliding."""
    stories: list[dict[str, Any]] = []
    seen: set[str] = set()
    for url in _market_news_rss_urls(market):
        try:
            response = requests.get(url, headers=HEADERS, timeout=15)
            response.raise_for_status()
            for story in _news_from_rss(response.text, market):
                identity = str(story.get("url") or story.get("title") or "")
                if identity and identity not in seen:
                    seen.add(identity)
                    stories.append(story)
        except Exception:
            continue
    return stories


def _filter_market_news(stories: list[dict[str, Any]], market: str) -> list[dict[str, Any]]:
    """Reject cross-market headlines before they reach the cache or UI.

    URL collision detection cannot catch two different URLs copied from the
    same regional feed.  Classify the complete story before accepting it so a
    Taiwan card cannot contain a Fed-only headline and a US card cannot contain
    a Taiwan-politics-only headline.  Global/cross-market stories remain
    eligible for both tabs, while the classification evidence is retained for
    the Mini App audit trail.
    """
    valid: list[dict[str, str]] = []
    for story in stories:
        title = str(story.get("title", "")).strip()
        url = str(story.get("url", "")).strip()
        if not title or not url:
            continue
        enriched: dict[str, Any] = dict(story)
        classification = classify_news_market(enriched)
        scope = classification["market_scope"]
        enriched["market_classification"] = classification
        # Unknown headlines have no auditable market scope.  Keeping them in
        # both tabs creates the exact false-routing failure this filter is
        # designed to prevent, so fail closed and let the source-health card
        # distinguish an empty scan from a provider failure.
        if scope == "unclassified":
            continue
        if scope in {"taiwan", "us"} and scope != market:
            continue
        enriched.update(classification)
        # Keep the legacy title/source/relevance fields for existing consumers,
        # while attaching the canonical NewsStory contract used by release/UI.
        canonical = build_news_intelligence([enriched], market=scope)["stories"]
        if canonical:
            enriched.update(canonical[0])
            enriched["market"] = scope
        valid.append(enriched)
    # Keep the complete bounded, market-compatible provider pool here.  The
    # canonical intelligence builder owns eligibility, dedupe, provider
    # diversity and the final public Top-N projection.  Truncating by adapter
    # order at this boundary lets a burst of generic SEC filings starve later
    # eligible Anue/Yahoo/Google stories before their relevance is evaluated.
    return valid


def _news_identity(stories: list[dict[str, Any]]) -> frozenset[str]:
    """Return scoped article identities for collision detection.

    Global/cross-market stories may legitimately appear in both regional
    panels, so only explicitly routed Taiwan/US stories participate in the
    duplicate-payload guard.
    """
    identities: set[str] = set()
    for story in stories:
        raw_classification = story.get("market_classification")
        classification: dict[str, Any] = raw_classification if isinstance(raw_classification, dict) else {}
        scope = str(story.get("market") or classification.get("market_scope") or "").casefold()
        if scope in {"global", "cross_market"}:
            continue
        identity = str(story.get("url") or story.get("title", "")).strip()
        if identity:
            identities.add(f"{scope}|{identity}")
    return frozenset(identities)


def _news_lists_collide(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    """Detect identical or near-identical payloads despite provider reordering."""
    first, second = _news_identity(left), _news_identity(right)
    if not first or not second:
        return False
    return len(first & second) / min(len(first), len(second)) >= 0.8


def _build_news_snapshot_primary() -> dict[str, Any]:
    """Collect news independently so one market's outage does not hide the other."""
    checked_at = datetime.now().astimezone().isoformat()
    result: dict[str, Any] = {"taiwan": [], "us": [], "errors": [], "diagnostics": [], "source_health": []}
    for market in ("taiwan", "us"):
        try:
            result[market] = _filter_market_news(fetch_market_news(market), market)
            provider_state = _LAST_OFFICIAL_NEWS_HEALTH.get(market, {}).get("source_health", [])
            enabled_states = [
                str(item.get("status") or "").casefold()
                for item in provider_state
                if str(item.get("status") or "").casefold() != "disabled"
            ]
            failed_states = {"failed", "rate_limited", "parse_failed", "provider_failed", "scan_failed"}
            all_failed = bool(enabled_states) and all(state in failed_states for state in enabled_states)
            result["source_health"].append({
                "key": f"news_{market}", "label": f"{market} market news",
                "source_tier": "discovery", "source_url": ANUE_CATEGORY_URLS[market],
                "status": "healthy" if result[market] else "failed" if all_failed else "no_event",
                "checked_at": checked_at, "item_count": len(result[market]),
                "data_gap": "request_failed" if all_failed else None,
                "provider_count": len(enabled_states),
                "successful_provider_count": sum(state in {"healthy", "no_event"} for state in enabled_states),
                "failed_provider_count": sum(state in failed_states for state in enabled_states),
            })
        except Exception:
            result["errors"].append(f"{market}新聞資料暫時無法取得")
            result["source_health"].append({
                "key": f"news_{market}", "label": f"{market} market news",
                "source_tier": "discovery", "source_url": ANUE_CATEGORY_URLS[market],
                "status": "failed", "checked_at": checked_at,
                "item_count": 0, "data_gap": "request_failed",
            })
        official_state = _LAST_OFFICIAL_NEWS_HEALTH.get(market)
        if official_state:
            for provider in official_state.get("source_health", []):
                provider_id = str(provider.get("provider", "unknown"))
                registry_item = next(
                    (item for item in provider_registry() if item.get("provider_id") == provider_id),
                    {},
                )
                source_tier = str(provider.get("source_tier") or registry_item.get("authority_tier") or "unknown")
                result["source_health"].append({
                    "key": f"news_{market}_{provider_id}",
                    "legacy_key": f"official_news_{market}_{provider_id}",
                    "label": f"{provider_id} {source_tier} news",
                    "provider": provider_id,
                    "source_tier": source_tier,
                    "source_url": provider.get("source_url"),
                    "status": provider.get("status", "failed"),
                    "checked_at": checked_at,
                    "item_count": provider.get("item_count", 0),
                    "data_gap": None if provider.get("status") in {"healthy", "no_event", "disabled"} else provider.get("status"),
                    "market": market,
                })

        # Bind provider counts to the market-scoped stories that survived
        # semantic routing.  A shared feed may return headlines successfully
        # while every item is rejected as unclassified or cross-market; using
        # the raw count as ``item_count`` then creates the impossible release
        # state ``stories=0 + provider available``.  Keep that raw count for
        # diagnostics and expose the filtered count to release/UI consumers.
        accepted_by_provider: Counter[str] = Counter(
            str(story.get("provider") or "unknown")
            for story in result.get(market, [])
            if isinstance(story, dict)
        )
        for row in result["source_health"]:
            if not isinstance(row, dict) or row.get("market") != market:
                continue
            if row.get("key") == f"news_{market}":
                continue
            provider_id = str(row.get("provider") or "unknown")
            raw_count = row.get("item_count")
            try:
                raw_count = max(0, int(raw_count or 0))
            except (TypeError, ValueError):
                raw_count = 0
            filtered_count = accepted_by_provider.get(provider_id, 0)
            row["raw_item_count"] = raw_count
            row["filtered_item_count"] = filtered_count
            row["item_count"] = filtered_count
            if raw_count > 0 and filtered_count == 0 and row.get("status") == "healthy":
                row["status"] = "no_event"
                row["data_gap"] = "filtered_no_market_match"

    # A transient CDN/cache response must never be presented as two different
    # markets.  If both lists are identical (or nearly identical), refresh both from
    # market-specific RSS queries; if that still fails, disclose the affected
    # feed instead of showing misleading duplicate headlines.
    if result["taiwan"] and result["us"] and _news_lists_collide(result["taiwan"], result["us"]):
        result["diagnostics"].append("台股與美股新聞來源回傳相同內容，已啟用市場分流備援")
        for market in ("taiwan", "us"):
            try:
                fallback = _filter_market_news(fetch_market_news_fallback(market), market)
                if fallback:
                    result[market] = fallback
                    health = next(item for item in result["source_health"] if item["key"] == f"news_{market}")
                    health.update({
                        "source_url": _market_news_rss_url(market),
                        "source_tier": "discovery",
                        "fallback_used": True,
                        "item_count": len(fallback),
                        "data_gap": None,
                    })
            except Exception:
                # Keep the original list until the final collision check so a
                # single fallback outage does not erase otherwise useful data.
                continue
        if result["taiwan"] and result["us"] and _news_lists_collide(result["taiwan"], result["us"]):
            taiwan_ids = _news_identity(result["taiwan"])
            distinct_us = [
                story for story in result["us"]
                if f"us|{story.get('url') or story.get('title', '')}" not in taiwan_ids
            ]
            if distinct_us:
                result["us"] = distinct_us
                result.setdefault("diagnostics", []).append("美股來源含可區分內容，已保留市場分流結果")
            else:
                result["us"] = []
                result["errors"].append("美股新聞資料暫時無法與台股來源區分")
                health = next(item for item in result["source_health"] if item["key"] == "news_us")
                health.update({"status": "failed", "item_count": 0, "data_gap": "duplicate_market_payload"})
    return result


def _default_news_interest_context() -> dict[str, list[str]]:
    """Collect safe public context for the release-bound interest graph."""
    context: dict[str, list[str]] = {
        "tracked_tickers": [],
        "research_tickers": [],
        "tracked_sectors": [],
        "active_event_topics": [],
        "creator_mentions": [],
    }
    try:
        from src.market_data import WATCHLIST

        context["tracked_tickers"] = [str(item.get("ticker")) for item in WATCHLIST if item.get("ticker")]
    except (ImportError, AttributeError):
        pass
    try:
        from src.research_cards import load_research_cards

        report = load_research_cards()
        context["research_tickers"] = [
            str(item.get("ticker"))
            for item in report.get("candidates", [])
            if isinstance(item, dict) and item.get("ticker")
        ]
        context["tracked_sectors"] = [
            str(item.get("sector"))
            for item in report.get("candidates", [])
            if isinstance(item, dict) and item.get("sector")
        ]
    except (ImportError, OSError, ValueError, TypeError):
        pass
    # The event ledger is local release context only.  It contributes matched
    # topic terms to the interest graph; it never elevates risk or bypasses the
    # official-source and market-sync gates.
    try:
        ledger_path = Path("site/data/event-ledger.json")
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        for event in (ledger.get("events") or {}).values():
            if not isinstance(event, dict):
                continue
            title = str(event.get("last_title") or "").casefold()
            context["active_event_topics"].extend(
                term for term in _GLOBAL_EVENT_TERMS if term.casefold() in title
            )
    except (OSError, ValueError, TypeError):
        pass
    return {key: list(dict.fromkeys(value)) for key, value in context.items()}


def _official_event_interest_topics(official_events: dict[str, Any] | None) -> list[str]:
    """Extract bounded active-event terms from the *current* official scan.

    The news interest graph must not rely solely on the previous release's
    event ledger.  This helper receives the same official snapshot that will
    be published with the market release and returns only fixed vocabulary
    matches, so arbitrary provider text cannot become a ranking rule.
    """
    if not isinstance(official_events, dict):
        return []
    topics: list[str] = []
    for event in official_events.get("items") or []:
        if not isinstance(event, dict):
            continue
        text = " ".join(
            str(event.get(field) or "")
            for field in ("title", "brief_summary", "summary", "event_type", "category", "short_label", "topic_key")
        ).casefold()
        topics.extend(
            term for term in _OFFICIAL_EVENT_CONTEXT_TERMS
            if term.casefold() in text
        )
    return list(dict.fromkeys(topics))[:32]


def build_news_snapshot(
    *,
    tracked_tickers: Iterable[str] | None = None,
    research_tickers: Iterable[str] | None = None,
    tracked_sectors: Iterable[str] | None = None,
    active_event_topics: Iterable[str] | None = None,
    creator_mentions: Iterable[str] | None = None,
    official_events: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add durable fallback and bind news to public release interest context."""
    defaults = _default_news_interest_context()
    current_event_topics = _official_event_interest_topics(official_events)
    interest_context = {
        "tracked_tickers": list(tracked_tickers) if tracked_tickers is not None else defaults["tracked_tickers"],
        "research_tickers": list(research_tickers) if research_tickers is not None else defaults["research_tickers"],
        "tracked_sectors": list(tracked_sectors) if tracked_sectors is not None else defaults["tracked_sectors"],
        "active_event_topics": list(active_event_topics) if active_event_topics is not None else list(dict.fromkeys([
            *defaults["active_event_topics"], *current_event_topics,
        ])),
        "creator_mentions": list(creator_mentions) if creator_mentions is not None else defaults["creator_mentions"],
    }
    checked_at = datetime.now().astimezone().isoformat()
    scan_reference_time = _parse_news_time(checked_at) or datetime.now(UTC)
    result = _build_news_snapshot_primary()
    cache = _load_news_cache()
    markets = cache.setdefault("markets", {})
    for market in ("taiwan", "us"):
        health = next((item for item in result.get("source_health", [])
                       if item.get("key") == f"news_{market}"), None)
        if health is None:
            health = {"key": f"news_{market}", "status": "failed", "item_count": 0}
            result.setdefault("source_health", []).append(health)
        if result.get(market):
            stories = _filter_market_news(result[market], market)
            # A polluted primary feed may leave only one or two valid US
            # headlines after semantic filtering.  Treat that as incomplete,
            # not healthy: try the market-specific RSS feed before caching the
            # partial payload.  If the fallback is unavailable, retain the
            # valid subset rather than inventing or borrowing another market.
            if len(stories) < 5:
                try:
                    fallback = _filter_market_news(fetch_market_news_fallback(market), market)
                except Exception:
                    fallback = []
                other = result.get("us" if market == "taiwan" else "taiwan", [])
                if fallback and not _news_lists_collide(fallback, other):
                    stories = fallback
                    health.update({"status": "healthy", "item_count": len(stories),
                                   "source_url": _market_news_rss_url(market),
                                   "fallback_used": True, "data_gap": None})
            result[market] = stories
            if not any(item.get("stale_used") for item in stories):
                existing_entry = markets.get(market)
                markets[market] = {
                    **(existing_entry if isinstance(existing_entry, dict) else {}),
                    "fetched_at": checked_at,
                    "stories": stories,
                }
            continue

        # A final category-specific attempt is useful when the primary provider
        # returned a shared shell or failed transiently.
        try:
            fallback = _filter_market_news(fetch_market_news_fallback(market), market)
        except Exception:
            fallback = []
        other = result.get("us" if market == "taiwan" else "taiwan", [])
        if fallback and not _news_lists_collide(fallback, other):
            result[market] = fallback
            health.update({"status": "healthy", "item_count": len(fallback),
                           "source_url": _market_news_rss_url(market),
                           "fallback_used": True, "data_gap": None})
            existing_entry = markets.get(market)
            markets[market] = {
                **(existing_entry if isinstance(existing_entry, dict) else {}),
                "fetched_at": checked_at,
                "stories": fallback,
            }
            continue

        cached = _filter_market_news(_recent_cached_stories(cache, market), market)
        if cached and not _news_lists_collide(cached, other):
            result[market] = cached
            health.update({"status": "stale", "item_count": len(cached),
                           "stale_used": True, "data_gap": "using_recent_news_cache"})
            result.setdefault("diagnostics", []).append(f"{market} news cache used")
        else:
            if health.get("status") == "no_event":
                health.update({"item_count": 0, "data_gap": None,
                               "no_event": True})
                result.setdefault("diagnostics", []).append(f"{market} news scan completed with no matching event")
            else:
                health.update({"status": "failed", "item_count": 0,
                               "data_gap": health.get("data_gap") or "request_failed"})
                result.setdefault("errors", []).append(f"{market} news unavailable")
    # Produce one release-bound intelligence view per market.  This is additive
    # to the legacy arrays so older Pages releases remain readable during a
    # rolling deployment.  Unknown URLs remain visible as data-gap rows but are
    # never linkable by the frontend or considered public-safe.
    for market in ("taiwan", "us"):
        stories = result.get(market) or []
        current_stories = [
            story for story in stories
            if isinstance(story, dict) and not story.get("stale_used")
        ]
        market_health = [
            row for row in result.get("source_health", [])
            if isinstance(row, dict)
            and (
                row.get("key") == f"news_{market}"
                or str(row.get("key") or "").startswith(f"news_{market}_")
                or str(row.get("key") or "").startswith(f"official_news_{market}_")
            )
        ]
        # Re-bind the final, post-fallback story set to provider health at the
        # last producer boundary.  Earlier collection diagnostics can be
        # replaced by a cache/fallback payload, so relying only on the initial
        # raw count would let stale provider volume leak back into the release
        # contract as "available" stories.
        accepted_by_provider: Counter[str] = Counter(
            str(story.get("provider") or "unknown")
            for story in current_stories
            if isinstance(story, dict)
        )
        for row in market_health:
            if str(row.get("key") or "") == f"news_{market}":
                continue
            provider_id = str(row.get("provider") or "unknown")
            raw_count = row.get("raw_item_count", row.get("item_count", 0))
            try:
                raw_count = max(0, int(raw_count or 0))
            except (TypeError, ValueError):
                raw_count = 0
            filtered_count = accepted_by_provider.get(provider_id, 0)
            row["raw_item_count"] = raw_count
            row["filtered_item_count"] = filtered_count
            row["item_count"] = filtered_count
            if raw_count > 0 and filtered_count == 0 and row.get("status") == "healthy":
                row["status"] = "no_event"
                row["data_gap"] = "filtered_no_market_match"
        current_intelligence = build_news_intelligence(
            current_stories,
            market=market,
            tracked_tickers=interest_context["tracked_tickers"],
            research_tickers=interest_context["research_tickers"],
            tracked_sectors=interest_context["tracked_sectors"],
            topics=(),
            active_event_topics=interest_context["active_event_topics"],
            creator_mentions=interest_context["creator_mentions"],
            source_health=market_health,
            limit=max(len(current_stories), 1),
            reference_time=scan_reference_time,
        )
        inventory_candidates = _inventory_candidates(
            cache, market, _parse_news_time(checked_at) or datetime.now(UTC),
        )
        intelligence = build_news_intelligence(
            current_stories,
            market=market,
            tracked_tickers=interest_context["tracked_tickers"],
            research_tickers=interest_context["research_tickers"],
            tracked_sectors=interest_context["tracked_sectors"],
            topics=(),
            active_event_topics=interest_context["active_event_topics"],
            creator_mentions=interest_context["creator_mentions"],
            source_health=market_health,
            limit=5,
            inventory_stories=inventory_candidates,
            reference_time=scan_reference_time,
        )
        _update_news_inventory(
            cache, market, current_intelligence.get("stories", []), checked_at,
            _parse_news_time(checked_at) or datetime.now(UTC),
        )
        # Reconcile once more after intelligence construction.  The
        # observability builder may receive a legacy provider-health row from
        # a cached/older producer and retain its raw ``item_count`` while the
        # final story set is empty.  Release validation must only see the
        # post-routing count; otherwise a valid no-event/degraded scan is
        # rejected as ``stories=0 + available provider items``.  Keep the raw
        # count for diagnostics, but make filtered/item_count and the
        # collection state authoritative at this final producer boundary.
        intelligence_rows = intelligence.get("source_health", [])
        if isinstance(intelligence_rows, list):
            public_stories = [
                story for story in intelligence.get("stories", [])
                if isinstance(story, dict)
            ]
            accepted_by_provider = Counter(
                str(story.get("provider") or "unknown")
                for story in public_stories
                if str(story.get("selection_lane") or "current") != "inventory"
            )
            failures = 0
            successes = 0
            failure_states = {"failed", "rate_limited", "parse_failed", "provider_failed", "scan_failed", "configuration_missing", "configuration_required", "critical"}
            for row in intelligence_rows:
                if not isinstance(row, dict) or str(row.get("key") or "") == f"news_{market}":
                    continue
                provider_id = str(row.get("provider") or "unknown")
                raw_count = row.get("raw_item_count", row.get("item_count", 0))
                try:
                    raw_count = max(0, int(raw_count or 0))
                except (TypeError, ValueError):
                    raw_count = 0
                filtered_count = accepted_by_provider.get(provider_id, 0)
                row["raw_item_count"] = raw_count
                row["filtered_item_count"] = filtered_count
                row["item_count"] = filtered_count
                if raw_count > 0 and filtered_count == 0 and row.get("status") == "healthy":
                    row["status"] = "no_event"
                    row["data_gap"] = "filtered_no_market_match"
                status = str(row.get("status") or "").casefold()
                if status in failure_states:
                    failures += 1
                elif status in {"healthy", "no_event", "stale"}:
                    successes += 1
            if public_stories:
                intelligence["collection_state"] = "degraded" if failures else "ready"
                intelligence["status"] = "ready"
            elif failures:
                intelligence["collection_state"] = "degraded" if successes else "source_failed"
                intelligence["status"] = "no_event"
            else:
                intelligence["collection_state"] = "no_event"
                intelligence["status"] = "no_event"
            intelligence["source_failure_count"] = failures
            summary = intelligence.get("scan_summary")
            if isinstance(summary, dict):
                summary["failed_provider_count"] = failures
                summary["successful_provider_count"] = successes
                summary["ranked_story_count"] = len(public_stories)
                summary["publicly_ranked"] = len(public_stories)
                summary["final_public_count"] = len(public_stories)
        result.setdefault("intelligence", {})[market] = intelligence
    result["provider_registry"] = provider_registry()
    result["interest_context"] = interest_context
    result["schema_version"] = "1.0"
    _save_news_cache(cache)
    return result
