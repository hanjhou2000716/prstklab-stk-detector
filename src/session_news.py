"""Release-bound, deterministic market-session news selection for briefing cards."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

_SLOT_TARGETS = {
    "morning": ("us", "close", "最近完成的美股收盤重點"),
    "pre_open": ("taiwan", "open", "台股開盤／盤前焦點"),
    "post_close": ("taiwan", "close", "台股收盤重點"),
    "us_premarket": ("us", "open", "美股盤前／開盤焦點"),
}
_MARKETS = {
    "taiwan": ("XTAI", "Asia/Taipei", "台股"),
    "us": ("NYSE", "America/New_York", "美股"),
}
_INDEX_NAMES = {
    "TAIEX": "加權指數", "TWII": "加權指數", "S&P 500": "標普500",
    "SPX": "標普500", "NASDAQ": "那斯達克綜合", "IXIC": "那斯達克綜合",
    "DJIA": "道瓊", "SOX": "費半",
}
REPORT_SUMMARY_MAX_CHARS = 420
_CJK = re.compile(r"[\u3400-\u9fff]")
_SENTENCE_END = re.compile(r"(?<=[。！？.!?])")


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _session_dates(market: str, as_of: datetime, mode: str) -> tuple[date | None, date | None]:
    calendar_name, market_timezone, _label = _MARKETS[market]
    local_day = as_of.astimezone(ZoneInfo(market_timezone)).date()
    try:
        import pandas_market_calendars as mcal

        calendar = mcal.get_calendar(calendar_name)
        schedule = calendar.schedule(
            start_date=local_day - timedelta(days=21),
            end_date=local_day + timedelta(days=1),
        )
    except Exception:
        return None, None
    sessions: list[tuple[date, datetime, datetime]] = []
    for session_day, row in schedule.iterrows():
        opened = row.get("market_open")
        closed = row.get("market_close")
        if opened is None or closed is None:
            continue
        opened_at = opened.to_pydatetime() if hasattr(opened, "to_pydatetime") else opened
        closed_at = closed.to_pydatetime() if hasattr(closed, "to_pydatetime") else closed
        sessions.append((session_day.date(), opened_at.astimezone(UTC), closed_at.astimezone(UTC)))
    if not sessions:
        return None, None
    target: date | None
    if mode == "close":
        eligible_sessions = [item for item in sessions if item[2] <= as_of]
        if not eligible_sessions:
            return None, None
        target = eligible_sessions[-1][0]
    else:
        today = next((item[0] for item in sessions if item[0] == local_day), None)
        eligible_dates = [item[0] for item in sessions if item[0] <= local_day]
        target = today or (eligible_dates[-1] if eligible_dates else None)
    if target is None:
        return None, None
    prior = [item[0] for item in sessions if item[0] < target]
    return target, prior[-1] if prior else None


def _news_candidates(snapshot: dict[str, Any], market: str) -> list[dict[str, Any]]:
    raw_news = snapshot.get("news")
    news: dict[str, Any] = raw_news if isinstance(raw_news, dict) else {}
    raw_intelligence = news.get("intelligence")
    intelligence: dict[str, Any] = raw_intelligence if isinstance(raw_intelligence, dict) else {}
    raw_market_news = intelligence.get(market)
    market_news: dict[str, Any] = raw_market_news if isinstance(raw_market_news, dict) else {}
    candidates = market_news.get("editorial_candidates")
    if not isinstance(candidates, list):
        candidates = market_news.get("stories")
    return [item for item in candidates if isinstance(item, dict)] if isinstance(candidates, list) else []


def _story_key(story: dict[str, Any]) -> str:
    return str(story.get("event_cluster_key") or story.get("dedupe_key") or story.get("canonical_url") or story.get("url") or story.get("title") or "").strip()


def _has_equity_market_relevance(story: dict[str, Any], market: str) -> bool:
    text = " ".join(
        str(story.get(key) or "")
        for key in ("title", "summary", "description", "topics", "sectors", "tickers")
    ).casefold()
    terms = (
        ("台股", "台灣股市", "台灣股票", "加權指數", "加權", "櫃買", "台指期", "taiex", "twii", "twse", "taiwan stocks", "taiwan equities", "taiwan stock market", "taiwan index")
        if market == "taiwan"
        else ("美股", "美國股市", "美國股票", "標普", "那斯達克", "道瓊", "費半", "s&p 500", "nasdaq", "dow jones", "djia", "sox", "us stocks", "u.s. stocks", "us equities", "u.s. equities", "us stock market", "u.s. stock market", "american stocks")
    )
    return any(term.casefold() in text for term in terms)


def _story_matches(story: dict[str, Any], market: str, target_day: date, previous_day: date | None, cutoff: datetime) -> tuple[bool, date | None, datetime | None]:
    if story.get("public_news_eligible") is not True:
        return False, None, None
    if str(story.get("market") or "").strip().casefold() != market:
        return False, None, None
    if not _has_equity_market_relevance(story, market):
        return False, None, None
    title = str(story.get("title") or "").strip()
    url = str(story.get("canonical_url") or story.get("url") or "").strip()
    published = _parse_time(story.get("published_at"))
    if not title or not url.startswith("https://") or published is None or published > cutoff:
        return False, None, None
    local_day = published.astimezone(ZoneInfo(_MARKETS[market][1])).date()
    if local_day != target_day and local_day != previous_day:
        return False, None, None
    return True, local_day, published


def _slot_terms(slot: str) -> tuple[str, ...]:
    if slot in {"morning", "post_close"}:
        return ("收盤", "close", "closing", "market wrap", "收市")
    return ("盤前", "開盤", "premarket", "pre-market", "opening", "開市")


def _candidate_rank(story: dict[str, Any], local_day: date, target_day: date, slot: str, market: str, published: datetime) -> tuple[Any, ...]:
    text = " ".join(str(story.get(key) or "") for key in ("title", "summary", "description", "topics", "sectors")).casefold()
    slot_match = int(any(term.casefold() in text for term in _slot_terms(slot)))
    index_terms = ("指數", "加權", "標普", "那斯達克", "道瓊", "費半", "index", "s&p", "nasdaq", "dow", "stocks", "equity")
    index_match = int(any(term.casefold() in text for term in index_terms))
    authority = str(story.get("source_tier") or story.get("authority_tier") or "").casefold()
    source_rank = {"official": 3, "primary": 3, "market": 2, "reputable": 1}.get(authority, 0)
    chinese = int(bool(_CJK.search(str(story.get("title") or "") + " " + str(story.get("summary") or ""))))
    return (int(local_day == target_day), slot_match, index_match, source_rank, chinese, published.timestamp(), _story_key(story))


def _quote_observation(quote_items: list[dict[str, Any]], market: str) -> dict[str, Any] | None:
    from src.briefing_cards import _quote_display_qualification

    preferred = ("TAIEX", "TWII") if market == "taiwan" else ("S&P 500", "NASDAQ", "DJIA", "SOX")
    names = {
        "TAIEX": "加權指數", "TWII": "加權指數", "S&P 500": "標普500",
        "NASDAQ": "那斯達克綜合指數", "DJIA": "道瓊指數", "SOX": "費半指數",
    }
    by_ticker = {str(item.get("ticker") or "").strip().upper(): item for item in quote_items if isinstance(item, dict)}
    for ticker in preferred:
        quote = by_ticker.get(ticker.upper())
        if not quote:
            continue
        qualification = _quote_display_qualification(quote, ticker)
        if (
            qualification.get("routine_eligible") is not True
            or qualification.get("state") not in {"live", "recent_close"}
        ):
            continue
        price = qualification.get("price")
        number = qualification.get("change_percent")
        if price is None or number is None:
            continue
        freshness = str(qualification.get("freshness") or "")
        name = names.get(ticker, _INDEX_NAMES.get(ticker, "市場指數"))
        direction = "上漲" if number > 0 else "下跌" if number < 0 else "持平"
        percent = f"{abs(number):.2f}%"
        observed_date = str(qualification.get("date") or "")
        label = "盤前報價" if freshness == "live" else "最近收盤"
        change_text = f"{direction}{percent}" if number else "持平（0.00%）"
        return {
            "text": f"{name}{label}{change_text}。",
            "ticker": ticker,
            "name": name,
            "price": price,
            "change_percent": number,
            "freshness": freshness,
            "observed_date": observed_date,
            "source": str(quote.get("quote_source") or quote.get("source_label") or quote.get("source") or ""),
        }
    return None


_QUOTE_SPECS = {
    "taiwan": (("TAIEX", "加權指數"), ("TPEx", "櫃買指數"), ("TXF", "台指期近月")),
    "us": (("S&P 500", "標普500"), ("NASDAQ", "那斯達克"), ("DJIA", "道瓊"), ("SOX", "費半"), ("NQ", "那指期貨"), ("ES", "標普期貨")),
}

def _quote_observations(
    quote_items: list[dict[str, Any]], market: str,
    target_day: date | None = None,
) -> list[dict[str, Any]]:
    from src.briefing_cards import _quote_display_qualification

    by_ticker = {
        str(item.get("ticker") or "").strip().upper(): item
        for item in quote_items
        if isinstance(item, dict)
    }
    observations: list[dict[str, Any]] = []
    for ticker, name in _QUOTE_SPECS.get(market, ()):
        quote = by_ticker.get(ticker.upper())
        if not quote:
            continue
        qualification = _quote_display_qualification(quote, ticker)
        if qualification.get("routine_eligible") is not True:
            continue
        if qualification.get("state") not in {"live", "recent_close"}:
            continue
        price = qualification.get("price")
        change = qualification.get("change_percent")
        if price is None or change is None:
            continue
        label = "盤前報價" if qualification.get("freshness") == "live" else "最近收盤"
        direction = "上漲" if change > 0 else "下跌" if change < 0 else "持平"
        text = (
            f"{name}{label}{direction}{abs(change):.2f}%"
            if change
            else f"{name}{label}持平（0.00%）"
        )
        observed_date = str(qualification.get("date") or "")
        if target_day is not None and observed_date and observed_date != target_day.isoformat():
            text += f"（{observed_date[5:].replace('-', '/')}，非今日）"
        observations.append(
            {
                "ticker": ticker,
                "name": name,
                "price": price,
                "change_percent": change,
                "freshness": qualification.get("freshness"),
                "observed_date": str(qualification.get("date") or ""),
                "text": text,
            }
        )
    return observations


def _statistics_sentence(
    snapshot: dict[str, Any], market: str, target_day: date | None = None,
) -> str | None:
    if market != "taiwan" or not isinstance(snapshot, dict):
        return None
    stats = snapshot.get("taiwan_market_statistics")
    if not isinstance(stats, dict):
        return None

    def on_target(component: dict[str, Any]) -> bool:
        # 2026-12-22 post-close: FMTQIK/BFI82U still carried 12/21 while
        # the target session was 12/22, and the summary printed the
        # stale turnover/breadth/flows with no date.  A component whose
        # observed date is not the target session never enters the
        # summary (the dated detail sections still show it, labelled).
        if target_day is None:
            return True
        observed = str(component.get("observed_date") or "")
        return not observed or observed == target_day.isoformat()

    parts: list[str] = []
    turnover_raw = stats.get("turnover")
    turnover: dict[str, Any] = turnover_raw if isinstance(turnover_raw, dict) else {}
    trade_value = turnover.get("trade_value")
    if on_target(turnover) and isinstance(trade_value, (int, float)) and not isinstance(trade_value, bool):
        if trade_value > 1e8:
            parts.append(f"成交金額 {trade_value / 1e8:,.0f} 億元")
        else:
            parts.append(f"成交金額 {trade_value:,.0f}")
    breadth_raw = stats.get("breadth")
    breadth: dict[str, Any] = breadth_raw if isinstance(breadth_raw, dict) else {}
    advancing = breadth.get("advancing")
    declining = breadth.get("declining")
    if (
        on_target(breadth)
        and breadth.get("scope_verified") is True
        and isinstance(advancing, (int, float))
        and not isinstance(advancing, bool)
        and isinstance(declining, (int, float))
        and not isinstance(declining, bool)
    ):
        parts.append(f"上漲 {advancing:.0f} 家、下跌 {declining:.0f} 家")
    flows_raw = stats.get("institutional_flows")
    flows: dict[str, Any] = flows_raw if isinstance(flows_raw, dict) else {}
    net = flows.get("total_net")
    if on_target(flows) and isinstance(net, (int, float)) and not isinstance(net, bool):
        if abs(net) > 1e8:
            label = "買超" if net > 0 else "賣超" if net < 0 else "買賣相抵"
            parts.append(f"三大法人合計{label} {abs(net / 1e8):,.1f} 億元")
        else:
            parts.append(f"三大法人合計淨額 {net:+,.0f}")
    return "；".join(parts) + "。" if parts else None


_SLOT_WATCH = {
    "morning": "接下來看台股開盤能否承接美股與台指期夜盤方向，並留意匯率與外資期貨部位變化。",
    "pre_open": "開盤後看量能是否跟上、權值股與族群擴散程度，以及台指期與現貨是否收斂。",
    "post_close": "接下來看美股與台指期夜盤能否延續，並留意法人籌碼與融資變化是否背離。",
    "us_premarket": "今晚看美股開盤後費半與台積電 ADR 連動，以及殖利率、VIX 是否放大波動。",
}


def _looks_truncated(text: str) -> bool:
    """True when source text ends mid-clause (e.g. 「…大漲1083」).

    Appending 。 to such a fragment manufactures a half sentence; callers
    must drop it instead of publishing it as a complete summary.
    """
    stripped = text.strip().rstrip("。！？.!?")
    if not stripped:
        return True
    if re.search(r"(?:大漲|大跌|上漲|下跌|漲幅|跌幅|升至|降至)\d+(?:\.\d+)?$", stripped):
        return True
    return stripped[-1] in "、，：；「『（【·-–—/／"


def _public_news_sentence(story: dict[str, Any]) -> str | None:
    from src.headline_clean import clean_headline_sentence, is_junk_headline

    summary = _complete_summary_sentence(str(story.get("summary") or ""), max_length=96)
    if summary:
        cleaned = clean_headline_sentence(summary)
        if cleaned and not is_junk_headline(cleaned):
            return cleaned + "。"
        return None
    headline = clean_headline_sentence(" ".join(str(story.get("title") or "").split()))
    if is_junk_headline(headline):
        return None
    if not headline or len(headline) > 96 or _looks_truncated(headline):
        return None
    if headline[-1] not in "。！？.!?":
        headline += "。"
    return headline if not re.search(r"有效因子不足|暫不把新聞|價格參考|資料不足，暫", headline) else None


def _report_summary(
    *, slot: str, market: str, target_day: date | None,
    story: dict[str, Any] | None, story_day: date | None,
    quote: dict[str, Any] | None,
    quotes: list[dict[str, Any]] | None = None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One-sentence focus summary for the report header.

    User spec (2026-12-21, #1299): the focus/summary is a single sentence
    carrying the single most important item, not a multi-sentence digest
    with a news tail.  Quote/statistics facts lead as clauses of that one
    sentence; the selected story contributes at most one clause, and only
    when it is a complete sentence (never a truncated fragment).
    """
    clauses: list[str] = []
    fact_refs: list[dict[str, Any]] = []
    observations = quotes if quotes is not None else ([quote] if quote else [])
    if observations:
        clauses.append("；".join(str(o["text"]).rstrip("。") for o in observations[:4]))
        fact_refs.extend({"kind": "quote", "ticker": o.get("ticker"), "date": o.get("observed_date")} for o in observations[:4])
    stats_sentence = _statistics_sentence(snapshot or {}, market, target_day)
    if stats_sentence:
        clauses.append(stats_sentence.rstrip("。"))
        fact_refs.append({"kind": "statistics", "date": target_day.isoformat() if target_day else None})
    if story and not clauses:
        news_sentence = _public_news_sentence(story)
        if news_sentence:
            prefix = "新聞輔助（最近交易日參考）：" if story_day and target_day and story_day != target_day else "新聞輔助："
            clauses.append(prefix + news_sentence.rstrip("。！？.!?"))
            fact_refs.append({"kind": "news", "story_id": _story_key(story), "date": story_day.isoformat() if story_day else None})
    # Fit by dropping whole trailing clauses, never by cutting mid-sentence.
    while len(clauses) > 1 and len("；".join(clauses)) + 1 > REPORT_SUMMARY_MAX_CHARS:
        dropped = clauses.pop()
        if dropped.startswith("新聞輔助"):
            fact_refs = [ref for ref in fact_refs if ref.get("kind") != "news"]
    sentences = ["；".join(clauses) + "。"] if clauses else []
    text = sentences[0] if sentences else ""
    return {
        "schema_version": "report-summary-v1",
        "status": "ready" if text else "unavailable",
        "text": text or "目前沒有可核實的新聞或行情，總結暫未生成。",
        "sentences": sentences,
        "fact_refs": fact_refs,
        "slot": slot,
        "market_scope_key": market,
        "target_session_date": target_day.isoformat() if target_day else None,
    }


def _complete_summary_sentence(summary: str, *, max_length: int = 82) -> str | None:
    clean = " ".join(summary.split())
    if not clean or not _CJK.search(clean):
        return None
    pieces = [piece.strip() for piece in _SENTENCE_END.split(clean) if piece.strip()]
    candidate = pieces[0] if pieces else clean
    if _looks_truncated(candidate):
        return None
    if candidate[-1] not in "。！？.!?":
        candidate += "。"
    if len(candidate) > min(82, max_length):
        return None
    return candidate


def build_session_news_summary(
    snapshot: dict[str, Any],
    slot: str,
    as_of: datetime,
    quote_items: list[dict[str, Any]],
    *,
    market_scope_key: str | None = None,
) -> dict[str, Any]:
    """Select one public-gate-passed story and bind its summary to this release snapshot."""
    market, mode, session_kind = _SLOT_TARGETS.get(
        slot, (market_scope_key or "", "open", "當前市場時段焦點"),
    )
    if market not in _MARKETS:
        return {
            "status": "unavailable", "selection_reason": "unsupported_slot", "slot": slot,
            "market_scope_key": market_scope_key or "global", "session_kind": session_kind,
            "headline": "", "summary_sentences": ["時段無法核實，暫不選取新聞。", "資料不足，暫無可核實總結。"],
            "summary": "時段無法核實，暫不選取新聞。資料不足，暫無可核實總結。", "source": "", "source_url": "",
            "published_at": None, "story_id": "", "target_session_date": None,
            "reference_label": "資料不足", "quote_evidence": [],
            "report_summary": _report_summary(
                slot=slot, market="", target_day=None, story=None, story_day=None, quote=None,
            ),
        }
    target_day, previous_day = _session_dates(market, as_of, mode)
    candidates: list[tuple[tuple[Any, ...], dict[str, Any], date, datetime]] = []
    if target_day:
        seen: set[str] = set()
        for story in _news_candidates(snapshot, market):
            matched, local_day, published = _story_matches(story, market, target_day, previous_day, as_of)
            key = _story_key(story)
            if not matched or local_day is None or published is None or not key or key in seen:
                continue
            seen.add(key)
            candidates.append((_candidate_rank(story, local_day, target_day, slot, market, published), story, local_day, published))
    selected = max(candidates, key=lambda item: item[0]) if candidates else None
    label = _MARKETS[market][2]
    current_market_day = as_of.astimezone(ZoneInfo(_MARKETS[market][1])).date()
    quote_fact = _quote_observation(quote_items, market)
    quote_facts = _quote_observations(quote_items, market, target_day)
    quote_sentence = str(quote_fact["text"]) if quote_fact else None
    if selected and target_day is not None:
        _rank, story, story_day, published = selected
        from src.headline_clean import clean_headline_sentence

        headline = clean_headline_sentence(str(story.get("title") or "").strip())
        source = str(story.get("provider_name") or story.get("provider_display_name") or story.get("provider") or story.get("source") or "公開來源").strip()
        source_url = str(story.get("canonical_url") or story.get("url") or "").strip()
        if not source_url.startswith("https://"):
            source_url = ""
        market_sentence = quote_sentence or "行情資料不足，暫不合併判讀。"
        news_limit = max(0, 140 - len(market_sentence) - 1)
        source_sentence = _complete_summary_sentence(
            str(story.get("summary") or ""), max_length=news_limit,
        )
        news_sentence = source_sentence or "來源未提供可核實中文摘要，請參閱原文。"
        sentences = [news_sentence, market_sentence]
        is_target_session = story_day == target_day and (mode == "close" or target_day == current_market_day)
        status = "selected" if is_target_session else "recent_session_reference"
        reference_label = f"{label}目標時段｜資料日 {story_day.isoformat()}"
        if not is_target_session:
            reference_label = f"最近交易日參考｜{story_day.isoformat()}（非本日）"
        return {
            "status": status, "selection_reason": "session_relevance_rank", "slot": slot,
            "market_scope_key": market, "session_kind": session_kind,
            "target_session_date": target_day.isoformat(), "reference_label": reference_label,
            "headline": headline, "summary_sentences": sentences,
            "summary": " ".join(sentences), "source": source, "source_url": source_url,
            "published_at": published.isoformat(), "story_id": _story_key(story),
            "quote_evidence": [dict(item) for item in quote_items[:4] if isinstance(item, dict)],
            "report_summary": _report_summary(
                slot=slot, market=market, target_day=target_day,
                story=story, story_day=story_day, quote=quote_fact, quotes=quote_facts, snapshot=snapshot,
            ),
        }
    sentences = [
        "本時段未取得符合資格的市場新聞。",
        quote_sentence or "資料不足，暫無可核實總結。",
    ]
    status = "market_data_fallback" if quote_sentence else "unavailable"
    return {
        "status": status, "selection_reason": "no_eligible_session_news", "slot": slot,
        "market_scope_key": market, "session_kind": session_kind,
        "target_session_date": target_day.isoformat() if target_day else None,
        "reference_label": f"{label}目標時段｜資料日 {target_day.isoformat()}" if target_day else "時段日期未核實",
        "headline": "市場開收盤焦點｜新聞未取得" if quote_sentence else "資料不足，暫無可核實總結",
        "summary_sentences": sentences, "summary": " ".join(sentences),
        "source": "", "source_url": "", "published_at": None, "story_id": "",
        "quote_evidence": [dict(item) for item in quote_items[:4] if isinstance(item, dict)],
        "report_summary": _report_summary(
            slot=slot, market=market, target_day=target_day,
            story=None, story_day=None, quote=quote_fact, quotes=quote_facts, snapshot=snapshot,
        ),
    }


def bind_session_news_identity(summary: dict[str, Any], release_id: Any, snapshot_id: Any) -> dict[str, Any]:
    """Return a copy carrying the exact public release and snapshot identity."""
    market = str(summary.get("market_scope_key") or "")
    timezone_name = _MARKETS.get(market, ("", "UTC", ""))[1]
    raw_report_summary = summary.get("report_summary")
    report_summary = dict(raw_report_summary) if isinstance(raw_report_summary, dict) else _report_summary(
        slot=str(summary.get("slot") or ""), market=market, target_day=None,
        story=None, story_day=None, quote=None,
    )
    report_summary.update({
        "release_id": str(release_id or ""),
        "snapshot_id": str(snapshot_id or ""),
    })
    return {
        **summary,
        "schema_version": "session-news-summary-v1",
        "timezone": timezone_name,
        "release_id": str(release_id or ""),
        "snapshot_id": str(snapshot_id or ""),
        "report_summary": report_summary,
    }
