"""Build and verify an immutable public release manifest.

The manifest is the join point for market, research and event artifacts.  A
Mini App must never combine files from different releases: callers validate
the manifest first and only then load the hash-addressed artifacts.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.alert_orchestrator import notification_key_and_origin
from src.artifact_contract import validate_release, validate_source_health
from src.atomic_file import replace_with_retry
from src.bootstrap_release import BOOTSTRAP_MAX_BYTES, BOOTSTRAP_NAME, build_bootstrap_snapshot
from src.creator_artifact import validate_creator_artifact
from src.creator_release import validate_creator_release
from src.event_ledger import (
    event_source_url,
    normalize_source_url,
    sanitize_event_ledger_document,
)
from src.external_observability_contract import (
    CREATOR_OBSERVABILITY_FIELDS,
    EXTERNAL_OBSERVABILITY_FIELDS,
    normalize_external_observability,
)
from src.financialjuice_release_contract import (
    apply_financialjuice_release_boundary,
    attach_financialjuice_release_diagnostic,
    financialjuice_event_fingerprint,
    financialjuice_quarantine_fingerprints,
    is_financialjuice_row,
    validate_financialjuice_release,
)
from src.production_acceptance import (
    production_research_contract_errors,
    validate_production_bundle,
)
from src.research_fallback import mark_stale_research_fallback

DEFAULT_ARTIFACTS = {
    "market.json": Path("site/data/market.json"),
    "research-report.json": Path("site/data/research-report.json"),
    "event-ledger.json": Path("site/data/event-ledger.json"),
}

ALERT_INDEX_NAME = "alert-index.json"
ALERT_LOOKUP_NAME = "alert-lookup-root.json"
ALERT_ARTIFACT_PREFIX = "alerts"
MAX_ALERT_INDEX_ROWS = 1000
ALERT_RETENTION_DAYS = 30
ALERT_LOOKUP_NODE_MAX_BYTES = 64 * 1024
CANONICAL_HASH_VERSION = 2
PUBLIC_ALERT_IDENTITY_VERSION = "public-alert-identity-v1"
YAHOO_ARTICLE_IDENTITY_VERSION = "public-yahoo-article-v1"
PUBLIC_ALERT_NEWS_SOURCES = frozenset({
    "google_news", "cnyes", "reuters", "yahoo_news", "yahoo_finance", "market_news",
})

SOURCE_HEALTH_ARTIFACT = "source-health.json"
PUBLISHABLE_RELEASE_STATUSES = frozenset({"ready", "ready_with_quarantine"})


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _public_alert_identity(
    event: dict[str, Any], *, morning_yahoo_article_ids: bool = False,
) -> tuple[str, str, str]:
    """Return a release-facing identity for ordinary sourced news only.

    Delivery claims remain keyed by the existing event ledger.  The public
    archive needs a finer identity because its immutable rows cannot safely
    collapse two articles merely because they mention the same company in a
    short time bucket.
    """
    source = str(event.get("source_key") or event.get("source") or "").strip().casefold()
    yahoo_article = (
        morning_yahoo_article_ids
        and source == "yahoo taiwan finance"
        and str(event.get("provider") or "").strip().casefold() == "yahoo_finance"
        and not any(event.get(key) for key in ("notification_key", "event_key", "notification_id"))
    )
    kind = str(event.get("kind") or "").strip().casefold()
    if (
        is_financialjuice_row(event)
        or (source not in PUBLIC_ALERT_NEWS_SOURCES and not yahoo_article)
        or kind in {"market_signal", "official_event", "scheduled_briefing", "financialjuice"}
        or source == "financialjuice"
        or event.get("required_for_release") is True
        or event.get("required_for_notification") is True
        or event.get("notification_eligible") is True
    ):
        return "", "", ""
    try:
        if float(event.get("vendor_importance") or event.get("importance") or 0) >= 9:
            return "", "", ""
    except (TypeError, ValueError):
        pass
    try:
        canonical_url = normalize_source_url(event_source_url(event))
    except ValueError:
        return "", "", ""
    published = _parse_artifact_time(event.get("published_at") or event.get("released_at"))
    if not canonical_url or published is None:
        return "", "", ""
    if yahoo_article:
        # The feed's article permalink survives editorial revisions. Keep it
        # separate from the ledger claim and the immutable per-release content.
        article = urlparse(canonical_url)
        if (
            article.scheme != "https"
            or article.netloc != "tw.stock.yahoo.com"
            or not re.fullmatch(r"/news/[^/]+\.html", article.path)
        ):
            return "", "", ""
        article_identity = {"version": YAHOO_ARTICLE_IDENTITY_VERSION, "canonical_url": canonical_url}
        digest = hashlib.sha256(_canonical_json(article_identity)).hexdigest()
        return f"yahoo-article-v1-{digest}", YAHOO_ARTICLE_IDENTITY_VERSION, digest
    published_at = published.isoformat()
    content = {
        "title": " ".join(str(event.get("title") or event.get("brief_title") or "").split()).casefold(),
        "event": " ".join(str(event.get("event") or event.get("summary") or "").split()).casefold(),
        "brief_summary": " ".join(str(event.get("brief_summary") or "").split()).casefold(),
    }
    content_fingerprint = hashlib.sha256(_canonical_json(content)).hexdigest()
    material = {
        "version": PUBLIC_ALERT_IDENTITY_VERSION,
        "source": source,
        "canonical_url": canonical_url,
        "published_at": published_at,
        "content_fingerprint": content_fingerprint,
    }
    identity_digest = hashlib.sha256(_canonical_json(material)).hexdigest()
    return f"news-v1-{identity_digest}", PUBLIC_ALERT_IDENTITY_VERSION, identity_digest


def _alert_filename(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip(".-")[:96]
    return safe or hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _alert_artifact_filename(notification_id: str, release_id: str) -> str:
    identity = f"{notification_id}\n{release_id}".encode()
    identity_digest = hashlib.sha256(identity).hexdigest()
    return f"{identity_digest}.json"


def _numeric_importance(event: dict[str, Any]) -> float:
    """Numeric importance only; string labels must not block quarantine.

    Live events carry string importance ("high-risk", "normal").  The old
    float(...) >= 9 check raised ValueError on those rows and the except
    branch returned False, so *every* such alert was non-quarantinable and
    one identity collision blocked the whole scheduled report again
    (2026-12-20 run 50564009686, after the #1293 quarantine fix).
    Only an explicit numeric importance >= 9 is high-importance.
    """
    for key in ("vendor_importance", "importance"):
        value = event.get(key)
        if isinstance(value, bool) or value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _optional_background_news(event: dict[str, Any], market: dict[str, Any]) -> bool:
    source = str(event.get("source_key") or event.get("source") or "").strip().casefold()
    kind = str(event.get("kind") or "").strip().casefold()
    if (
        is_financialjuice_row(event)
        or source not in PUBLIC_ALERT_NEWS_SOURCES
        or source == "financialjuice"
        or kind in {"market_signal", "official_event", "scheduled_briefing", "financialjuice"}
        or event.get("required_for_release") is True
        or event.get("required_for_notification") is True
        or event.get("notification_eligible") is True
    ):
        return False
    try:
        if float(event.get("vendor_importance") or event.get("importance") or 0) >= 9:
            return False
    except (TypeError, ValueError):
        return False

    briefing = market.get("briefing")
    if not isinstance(briefing, dict):
        briefing = {}
    required_evidence = {
        key: market.get(key)
        for key in ("report_summary", "session_news_summary", "summary_facts", "evidence", "quotes", "observations")
        if key in market
    }
    required_evidence["briefing"] = briefing
    haystack: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)
        elif isinstance(value, str):
            haystack.append(" ".join(value.split()).casefold())

    collect(required_evidence)
    url = normalize_source_url(event_source_url(event)).casefold()
    title = " ".join(str(event.get("title") or "").split()).casefold()
    fact = " ".join(str(event.get("event") or event.get("summary") or "").split()).casefold()
    if url and any(url in value for value in haystack):
        return False
    if len(title) >= 18 and any(title in value for value in haystack):
        return False
    if len(fact) >= 28 and any(fact in value for value in haystack):
        return False
    return True


def _alert_conflict_quarantinable(event: dict[str, Any]) -> bool:
    """Whether an identity collision may quarantine one alert, not the report.

    The canonical event key is deliberately coarse (topic + facts + time
    bucket), so two distinct observations of one developing story can share
    a notification identity while differing in title/observation.  Dropping
    that single alert artifact (ready_with_quarantine) keeps the scheduled
    report deliverable; explicitly required / official / high-importance
    rows still fail closed.
    """
    source = str(event.get("source_key") or event.get("source") or "").strip().casefold()
    kind = str(event.get("kind") or "").strip().casefold()
    if (
        is_financialjuice_row(event)
        or source == "financialjuice"
        or kind in {"market_signal", "official_event", "scheduled_briefing", "financialjuice"}
        or event.get("required_for_release") is True
        or event.get("required_for_notification") is True
        or event.get("notification_eligible") is True
    ):
        return False
    if _numeric_importance(event) >= 9:
        return False
    return True


def _identity_conflict(existing: dict[str, Any], proposed: dict[str, Any]) -> dict[str, Any]:
    left = {key: value for key, value in existing.items() if key != "created_at"}
    right = {key: value for key, value in proposed.items() if key != "created_at"}
    differing = sorted(key for key in set(left) | set(right) if left.get(key) != right.get(key))
    return {
        "reason": "immutable_alert_artifact_identity_conflict",
        "left_fingerprint": hashlib.sha256(_canonical_json(left)).hexdigest(),
        "right_fingerprint": hashlib.sha256(_canonical_json(right)).hexdigest(),
        "differing_fields": differing[:40],
    }


def canonical_alert_content_hash(
    event: dict[str, Any], *, public_short_message: str = "",
    brief_title: str = "", title: str = "", event_text: str = "",
) -> str:
    """Hash stable public alert content while excluding release metadata.

    Delivery receipts can cause the same market snapshot to be published in a
    later release.  This fingerprint lets the browser prove that the later
    alert is the same public event without treating changing quotes or
    timestamps as a material content change.
    """
    source_key = str(
        event.get("source_key") or event.get("source") or event.get("content_origin") or ""
    ).strip().casefold()
    public_summary = " ".join(str(public_short_message or brief_title or title).split())
    fact = " ".join(str(event_text or event.get("event") or event.get("summary") or title).split())
    payload = {
        "source_key": source_key,
        "public_summary": public_summary,
        "event": fact,
    }
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def _projection_evidence(source: dict[str, Any], *, identity_origin: str) -> dict[str, Any]:
    fields = (
        "source", "source_key", "source_trace", "notification_key", "event_key",
        "notification_id", "event_cluster_key", "observation_id", "briefing_id",
    )
    return {
        "identity_origin": identity_origin,
        "input_fingerprints": {
            name: hashlib.sha256(_canonical_json(source[name])).hexdigest()
            for name in fields if source.get(name) not in (None, "")
        },
    }


def _alert_projection(
    event: dict[str, Any], *, release_id: str, market_snapshot_id: str, created_at: str,
    session_news_summary: dict[str, Any] | None = None,
    identity_evidence: dict[str, Any] | None = None,
    morning_yahoo_article_ids: bool = False,
) -> dict[str, Any]:
    """Create the immutable public detail for one notification identity."""
    # Use the same identity as the delivery/event ledger. A cluster key groups
    # related stories and is not unique enough for immutable alert filenames.
    notification_id, public_identity_version, public_identity_fingerprint = _public_alert_identity(
        event, morning_yahoo_article_ids=morning_yahoo_article_ids,
    )
    identity_origin = "public_news"
    if not notification_id:
        notification_id, identity_origin = notification_key_and_origin(event)
    if not notification_id:
        notification_id = f"notification-{hashlib.sha256(_canonical_json(event)).hexdigest()[:24]}"
        identity_origin = "payload_hash"
    if identity_evidence is not None:
        identity_evidence.update(_projection_evidence(event, identity_origin=identity_origin))
    evidence = event.get("market_evidence")
    if not isinstance(evidence, list):
        evidence = []
    title = str(event.get("title") or event.get("event") or "市場事件").strip() or "市場事件"
    source_key = str(event.get("source_key") or event.get("source") or "").strip().casefold()
    if source_key == "financialjuice":
        from src.financialjuice_notification import financialjuice_public_short_message
        from src.telegram_client import PUBLIC_SUMMARY_VERSION, is_valid_public_summary

        stored_public_short_message = str(event.get("public_short_message") or "").strip()
        stored_version = str(event.get("public_summary_version") or "").strip()
        if stored_version == PUBLIC_SUMMARY_VERSION:
            # A v3 producer has already selected and audited the public fact.
            # The release renderer must preserve that exact text; silently
            # re-summarizing here would recreate the short-first-clause bug.
            if event.get("public_summary_status") != "ready":
                raise ValueError("financialjuice public summary is not ready")
            public_short_message = stored_public_short_message
        else:
            # Historical artifacts do not carry the v3 contract.  Generate a
            # compatible view for them, but never replace a valid v3 value
            # with a legacy fallback.
            generated_public_short_message = financialjuice_public_short_message(event)
            public_short_message = (
                generated_public_short_message
                if is_valid_public_summary(generated_public_short_message, source="financialjuice")
                else stored_public_short_message
            )
        if not is_valid_public_summary(public_short_message, source="financialjuice"):
            raise ValueError("financialjuice event has no valid public summary")
        brief_title = public_short_message
        # ``title`` is also consumed by older Mini App bundles.  Bind it to
        # the same canonical public sentence so an archived alert cannot show
        # a different raw headline from the Telegram message.
        title = public_short_message
    else:
        public_short_message = ""
        brief_title = str(event.get("brief_title") or title).strip() or title
    event_text = str(event.get("event") or title).strip() or title
    canonical_content_hash = canonical_alert_content_hash(
        event,
        public_short_message=public_short_message,
        brief_title=brief_title,
        title=title,
        event_text=event_text,
    )
    linked_markets = event.get("linked_markets")
    if not isinstance(linked_markets, list):
        linked_markets = [
            str(item.get("ticker") or "").strip()
            for item in evidence
            if isinstance(item, dict) and str(item.get("ticker") or "").strip()
        ]
    return {
        "schema_version": "1.0",
        "kind": event.get("kind") or "external_event",
        "source": event.get("source") or "公開來源",
        "source_key": event.get("source_key"),
        "notification_id": notification_id,
        "public_identity_version": public_identity_version or "legacy-delivery-identity",
        "public_identity_fingerprint": public_identity_fingerprint,
        "alert_id": str(
            event.get("alert_id")
            if event.get("alert_id") and event.get("alert_id") != event.get("event_cluster_key")
            else notification_id
        ),
        "event_cluster_key": event.get("event_cluster_key"),
        "release_id": release_id,
        "snapshot_id": str(event.get("snapshot_id") or market_snapshot_id),
        "observation_id": event.get("observation_id"),
        "created_at": created_at,
        "canonical_content_hash": canonical_content_hash,
        "canonical_hash_version": CANONICAL_HASH_VERSION,
        # Keep the headline aliases required by the Mini App.  Archived alert
        # artifacts are rendered independently of the live market snapshot.
        "title": title,
        "brief_title": brief_title,
        "public_short_message": public_short_message,
        "public_summary_version": event.get("public_summary_version"),
        "public_summary_status": event.get("public_summary_status"),
        "public_summary_reason": event.get("public_summary_reason"),
        "public_summary_source_field": event.get("public_summary_source_field"),
        "public_summary_evidence_fields": event.get("public_summary_evidence_fields") or [],
        "public_summary_char_count": event.get("public_summary_char_count") or len(public_short_message),
        "short_label": event.get("short_label") or event.get("source") or "公開事件",
        "event": event.get("event") or title,
        "linked_markets": linked_markets,
        "linked_market_details": event.get("linked_market_details") or [],
        "market_linkage_basis": event.get("market_linkage_basis") or [],
        "market_linkage_status": event.get("market_linkage_status") or "unresolved",
        "market_linkage_diagnostics": event.get("market_linkage_diagnostics") or [],
        "market_sync_confirmed": event.get("market_sync_confirmed") is True,
        "impact_confirmation": event.get("impact_confirmation") or {},
        "why_important": event.get("why_important") or event.get("importance_detail"),
        "possible_linkage": event.get("possible_linkage") or event.get("possible_impact") or event.get("market_context"),
        "stock_observation": event.get("stock_observation") or event.get("watch") or event.get("follow_up_observation"),
        "market_evidence": [item for item in evidence[:2] if isinstance(item, dict)],
        "source_evidence": event.get("source_evidence") or [],
        "source_trace": event.get("source_trace") or {},
        "vendor_importance": event.get("vendor_importance"),
        "prstk_risk_level": event.get("prstk_risk_level") or event.get("risk_level"),
        "prstk_risk": event.get("prstk_risk") or {},
        "notification_status": event.get("notification_status"),
        "notification_reason": event.get("notification_reason"),
        "session_news_summary": session_news_summary,
        "report_summary": (
            session_news_summary.get("report_summary")
            if isinstance(session_news_summary, dict)
            and isinstance(session_news_summary.get("report_summary"), dict)
            else None
        ),
    }


def _briefing_projection(
    briefing: dict[str, Any], *, release_id: str, market_snapshot_id: str, created_at: str,
) -> dict[str, Any]:
    """Create the immutable alert used by a scheduled multi-source briefing."""
    briefing_id = str(briefing.get("briefing_id") or "").strip()
    public_message = str(briefing.get("public_short_message") or "").strip()
    if not briefing_id or not public_message:
        raise ValueError("scheduled briefing has no public identity or message")
    if len(public_message) > 60 or "..." in public_message or "…" in public_message:
        raise ValueError("scheduled briefing public message violates the text contract")
    content_hash = str(briefing.get("canonical_content_hash") or "").strip()
    if not content_hash:
        raise ValueError("scheduled briefing has no canonical content hash")
    primary = briefing.get("primary_theme")
    if not isinstance(primary, dict):
        themes = briefing.get("themes")
        primary = themes[0] if isinstance(themes, list) and themes and isinstance(themes[0], dict) else {}
    # New release projections bind quote cards exclusively to the primary
    # theme.  The top-level fallback is retained only for legacy briefings
    # that predate the primary_theme contract; it prevents a generic quote
    # lane from being mistaken for event-specific evidence in new releases.
    quote_rows = primary.get("quote_evidence") or []
    if "primary_theme" not in briefing and not quote_rows:
        quote_rows = briefing.get("quote_evidence") or []
    primary_quote_evidence = []
    seen_tickers: set[str] = set()
    for item in quote_rows:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker") or "").strip().upper()
        if not ticker or ticker in seen_tickers or item.get("price") is None or item.get("change_percent") is None:
            continue
        try:
            if not math.isfinite(float(item["price"])) or not math.isfinite(float(item["change_percent"])):
                continue
        except (TypeError, ValueError):
            continue
        seen_tickers.add(ticker)
        primary_quote_evidence.append(item)
        if len(primary_quote_evidence) >= 2:
            break
    source_evidence = [
        item for item in (primary.get("source_evidence") or briefing.get("source_evidence") or briefing.get("evidence") or [])
        if isinstance(item, dict)
    ]
    themes = briefing.get("themes") or []
    secondary_signals = briefing.get("secondary_signals") or []
    displayed_event_keys = list(dict.fromkeys(
        str(value).strip()
        for value in (briefing.get("displayed_event_keys") or [])
        if str(value or "").strip()
    ))
    if primary.get("canonical_event_key") and primary["canonical_event_key"] not in displayed_event_keys:
        displayed_event_keys.insert(0, str(primary["canonical_event_key"]))
    primary_event = str(primary.get("what_happened") or briefing.get("assessment_summary") or briefing.get("overview") or public_message)
    market_card_projection = briefing.get("market_card_projection")
    if isinstance(market_card_projection, dict):
        market_card_projection = {
            **market_card_projection,
            "release_id": release_id,
            "snapshot_id": str(market_snapshot_id),
            "slot": str(briefing.get("slot") or market_card_projection.get("slot") or ""),
        }
    else:
        market_card_projection = None
    session_news_summary = briefing.get("session_news_summary")
    if isinstance(session_news_summary, dict):
        session_news_summary = {
            **session_news_summary,
            "release_id": release_id,
            "snapshot_id": str(market_snapshot_id),
        }
        nested_summary = session_news_summary.get("report_summary")
        if isinstance(nested_summary, dict):
            session_news_summary["report_summary"] = {
                **nested_summary,
                "release_id": release_id,
                "snapshot_id": str(market_snapshot_id),
            }
    else:
        session_news_summary = None
    report_summary = briefing.get("report_summary")
    if isinstance(report_summary, dict):
        report_summary = {
            **report_summary,
            "release_id": release_id,
            "snapshot_id": str(market_snapshot_id),
        }
    elif isinstance(session_news_summary, dict) and isinstance(session_news_summary.get("report_summary"), dict):
        report_summary = session_news_summary["report_summary"]
    else:
        report_summary = None
    return {
        "schema_version": "1.0",
        "kind": "market_briefing",
        "source": "PRStK 多來源市場判讀",
        "source_key": "scheduled_brief",
        "notification_id": briefing_id,
        "alert_id": briefing_id,
        "event_cluster_key": briefing_id,
        "release_id": release_id,
        "snapshot_id": str(market_snapshot_id),
        "observation_id": briefing.get("observation_id"),
        "created_at": created_at,
        "canonical_content_hash": content_hash,
        "canonical_hash_version": briefing.get("canonical_hash_version", 1),
        "title": public_message,
        "brief_title": public_message,
        "public_short_message": public_message,
        "short_label": "市場判讀",
        "event": primary_event,
        "linked_markets": [str(item.get("ticker")).strip() for item in primary_quote_evidence if str(item.get("ticker") or "").strip()],
        # Quote-led briefings do not have an event narrative.  Do not
        # manufacture the former generic three-line template in the
        # immutable projection; the structured briefing is the source of
        # truth for the current renderer.
        "why_important": primary.get("why_important") or "",
        "possible_linkage": primary.get("market_implication") or "",
        "stock_observation": primary.get("stock_observation") or "",
        "market_assessment": briefing.get("market_assessment") or {},
        "market_evidence": primary_quote_evidence,
        "source_evidence": source_evidence,
        "report_summary": report_summary,
        "briefing": {
            "slot": briefing.get("slot"),
            "slot_context": briefing.get("slot_context") or {},
            "as_of": briefing.get("as_of"),
            "themes": themes,
            "primary_theme": primary,
            "secondary_signals": secondary_signals[:3],
            "displayed_event_keys": displayed_event_keys,
            "observations": briefing.get("observations") or [],
            "morning_analysis": briefing.get("morning_analysis") or {},
            "market_card_projection": market_card_projection,
            "session_news_summary": session_news_summary,
            "report_summary": report_summary,
            "evidence": briefing.get("evidence") or [],
            "source_evidence": source_evidence,
            "quote_evidence": primary_quote_evidence,
            "market_assessment": briefing.get("market_assessment") or {},
            "decision_fingerprint": briefing.get("decision_fingerprint"),
            "decision_material": briefing.get("decision_material") or {},
            "evidence_fingerprint": briefing.get("evidence_fingerprint"),
            "evidence_material": briefing.get("evidence_material") or {},
            "summary_facts": briefing.get("summary_facts") or [],
            "comparison_notification_key": briefing.get("comparison_notification_key") or "",
            "material_changes": briefing.get("material_changes") or [],
            "delivery_eligible": briefing.get("delivery_eligible"),
            "suppression_reason": briefing.get("suppression_reason") or "",
        },
        "notification_status": briefing.get("status"),
        "notification_reason": briefing.get("notification_reason"),
    }


_UNRESOLVED_RECEIPT_STATES = {
    "accepted", "awaiting_inbox", "blocked", "delivery_uncertain", "delivery_unknown",
    "expired_not_attempted", "failed", "failed_not_sent", "missing", "missing_receipt",
    "not_attempted", "not_sent", "partial", "pending", "retryable", "sent", "unknown",
    "unverified", "verification_unavailable",
}
_RESOLVED_RECEIPT_STATES = {"delivered", "inbox_verified", "not_required", "suppressed", "verified"}


def _alert_receipt_state(item: dict[str, Any]) -> str:
    """Return a recipient-free receipt summary for the compact public index."""
    receipt_rows = item.get("delivery_receipts")
    if not isinstance(receipt_rows, list):
        receipt_rows = item.get("receipts")
    if isinstance(receipt_rows, list) and receipt_rows:
        states = [
            str(row.get("delivery_status") or row.get("receipt_state") or row.get("status") or "unknown").strip().lower()
            for row in receipt_rows if isinstance(row, dict)
        ]
        if not states or any(state in _UNRESOLVED_RECEIPT_STATES or state not in _RESOLVED_RECEIPT_STATES for state in states):
            return "pending"
        if all(state == "suppressed" for state in states):
            return "suppressed"
        if all(state == "not_required" for state in states):
            return "not_required"
        return "delivered"
    if item.get("receipt_required") is True:
        return "pending"
    status = str(
        item.get("delivery_status") or item.get("delivery_result") or item.get("receipt_status")
        or item.get("notification_status") or ""
    ).strip().lower()
    if status in _UNRESOLVED_RECEIPT_STATES:
        return "pending"
    if status in _RESOLVED_RECEIPT_STATES:
        return "delivered" if status not in {"not_required", "suppressed"} else status
    return "unknown"


def _alert_has_pending_receipt(item: dict[str, Any]) -> bool:
    return _alert_receipt_state(item) == "pending"


def _publish_alert_artifacts(
    *, root: Path, market: dict[str, Any], release_id: str, created_at: str,
    resolved: dict[str, Path], hashes: dict[str, str], morning_yahoo_article_ids: bool = False,
) -> dict[str, Any]:
    """Write release-bound alert details and a bounded historical index.

    Alert files are release-specific and therefore never overwritten when the
    same notification is observed again in a later release.  The index is the
    only lookup table; the browser verifies its hash through the current
    manifest before it follows an archived deep link.
    """
    alert_dir = root / "site" / "data" / ALERT_ARTIFACT_PREFIX
    alert_dir.mkdir(parents=True, exist_ok=True)
    index_path = root / "site" / "data" / ALERT_INDEX_NAME
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    quarantined_fingerprints = financialjuice_quarantine_fingerprints(market)
    raw_briefing = market.get("briefing")
    briefing: dict[str, Any] = raw_briefing if isinstance(raw_briefing, dict) else {}
    view_snapshot = copy.deepcopy(build_bootstrap_snapshot(
        copy.deepcopy(market),
        release_id=release_id,
        created_at=created_at,
        alert_index_coverage="current_release",
    ))
    notification_view_context = copy.deepcopy({
        "schema_version": "1.0",
        "release_id": release_id,
        "snapshot_id": str(market.get("snapshot_id") or ""),
        "generated_at": market.get("generated_at") or created_at,
        "data_status": market.get("data_status"),
        "markets": view_snapshot.get("markets") or {},
        "indices": view_snapshot.get("indices") or [],
        "quotes": view_snapshot.get("quotes") or [],
        "macro_quotes": view_snapshot.get("macro_quotes") or [],
        "risk": view_snapshot.get("risk") or {},
        "briefing": view_snapshot.get("briefing") or {},
    })
    historical_briefing = notification_view_context["briefing"]
    if isinstance(historical_briefing, dict):
        for field in (
            "themes", "primary_theme", "secondary_signals", "observations", "evidence",
            "source_evidence", "market_card_projection", "session_news_summary", "report_summary",
        ):
            value = briefing.get(field)
            if value is not None:
                historical_briefing[field] = value
        historical_briefing["release_id"] = release_id
        historical_briefing["snapshot_id"] = str(market.get("snapshot_id") or "")
        for key in ("market_card_projection", "session_news_summary", "report_summary"):
            nested = historical_briefing.get(key)
            if isinstance(nested, dict):
                nested["release_id"] = release_id
                nested["snapshot_id"] = str(market.get("snapshot_id") or "")
        session = historical_briefing.get("session_news_summary")
        if isinstance(session, dict) and isinstance(session.get("report_summary"), dict):
            session["report_summary"]["release_id"] = release_id
            session["report_summary"]["snapshot_id"] = str(market.get("snapshot_id") or "")
    raw_session_news = briefing.get("session_news_summary")
    session_news_summary = ({
        **raw_session_news,
        "release_id": release_id,
        "snapshot_id": str(market.get("snapshot_id") or ""),
    } if isinstance(raw_session_news, dict) else None)
    if isinstance(session_news_summary, dict) and isinstance(session_news_summary.get("report_summary"), dict):
        session_news_summary["report_summary"] = {
            **session_news_summary["report_summary"],
            "release_id": release_id,
            "snapshot_id": str(market.get("snapshot_id") or ""),
        }
    # The retained immutable files are the source of truth.  Reusing a stale
    # index row can keep a deleted/moved artifact addressable and was the
    # reason historical files existed without a matching current index row.
    # Rebuild every row from the files on each release instead.
    for path in sorted(alert_dir.glob("*.json")):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if (
            isinstance(item, dict)
            and item.get("notification_id")
            and item.get("release_id")
            and not (
                is_financialjuice_row(item)
                and financialjuice_event_fingerprint(item) in quarantined_fingerprints
            )
        ):
            rows[(str(item["notification_id"]), str(item["release_id"]))] = {
                "notification_id": item["notification_id"],
                "release_id": item["release_id"],
                "snapshot_id": item.get("snapshot_id"),
                "observation_id": item.get("observation_id"),
                "canonical_content_hash": item.get("canonical_content_hash"),
                "canonical_hash_version": item.get("canonical_hash_version"),
                "receipt_state": _alert_receipt_state(item),
                "pending_receipt": _alert_has_pending_receipt(item),
                "path": f"{ALERT_ARTIFACT_PREFIX}/{path.name}",
                "sha256": sha256_file(path),
                "created_at": item.get("created_at"),
            }
    event_block = market.get("events") if isinstance(market, dict) else None
    events = event_block.get("items", []) if isinstance(event_block, dict) else []
    proposals: dict[tuple[str, str], list[tuple[dict[str, Any], bool, dict[str, Any], bool]]] = {}
    duplicate_projection_count = 0

    def add_projection(artifact: dict[str, Any], *, optional: bool, evidence: dict[str, Any], quarantinable: bool = False) -> None:
        key = (str(artifact["notification_id"]), release_id)
        proposal_rows = proposals.setdefault(key, [])
        proposed_content = {name: value for name, value in artifact.items() if name != "created_at"}
        if any(
            {name: value for name, value in prior.items() if name != "created_at"} == proposed_content
            for prior, _, _, _ in proposal_rows
        ):
            nonlocal duplicate_projection_count
            duplicate_projection_count += 1
            return
        proposal_rows.append((artifact, optional, evidence, quarantinable))

    for event in events:
        if not isinstance(event, dict):
            continue
        evidence: dict[str, Any] = {}
        artifact = _alert_projection(
            copy.deepcopy(event), release_id=release_id,
            market_snapshot_id=str(market.get("snapshot_id") or ""),
            created_at=created_at,
            session_news_summary=copy.deepcopy(session_news_summary),
            identity_evidence=evidence, morning_yahoo_article_ids=morning_yahoo_article_ids,
        )
        artifact["notification_view_context"] = copy.deepcopy(notification_view_context)
        add_projection(artifact, optional=_optional_background_news(event, market), evidence=evidence, quarantinable=_alert_conflict_quarantinable(event))
    session_briefing = market.get("briefing") if isinstance(market, dict) else None
    if isinstance(session_briefing, dict) and session_briefing.get("notification_eligible") is True:
        artifact = _briefing_projection(
            copy.deepcopy(session_briefing),
            release_id=release_id,
            market_snapshot_id=str(market.get("snapshot_id") or ""),
            created_at=created_at,
        )
        artifact["notification_view_context"] = copy.deepcopy(notification_view_context)
        add_projection(artifact, optional=False, evidence=_projection_evidence(session_briefing, identity_origin="briefing_id"))

    quarantined_conflicts: list[dict[str, Any]] = []
    fatal_conflicts: list[dict[str, Any]] = []
    staged: list[tuple[tuple[str, str], Path, str, dict[str, Any]]] = []
    for identity, candidates in sorted(proposals.items()):
        unique_candidates: list[tuple[dict[str, Any], bool, dict[str, Any], bool]] = []
        for candidate, optional, provenance, quarantinable in candidates:
            content = {name: value for name, value in candidate.items() if name != "created_at"}
            if not any(
                {name: value for name, value in prior.items() if name != "created_at"} == content
                for prior, _, _, _ in unique_candidates
            ):
                unique_candidates.append((candidate, optional, provenance, quarantinable))
        if len(unique_candidates) > 1:
            left, _, left_provenance, _ = unique_candidates[0]
            right, _, right_provenance, _ = unique_candidates[1]
            diagnostic = {
                "notification_id": identity[0],
                "release_id": identity[1],
                "conflict_origin": "candidate_projections",
                "left_projection": left_provenance,
                "right_projection": right_provenance,
                **_identity_conflict(left, right),
            }
            if all(optional or quarantinable for _, optional, _, quarantinable in unique_candidates):
                rows.pop(identity, None)
                reason = (
                    "optional_background_identity_conflict"
                    if all(optional for _, optional, _, _ in unique_candidates)
                    else "candidate_identity_conflict_quarantined"
                )
                quarantined_conflicts.append({**diagnostic, "reason": reason})
            else:
                fatal_conflicts.append(diagnostic)
            continue

        artifact, optional, provenance, quarantinable = unique_candidates[0]
        filename = _alert_artifact_filename(identity[0], identity[1])
        path = alert_dir / filename
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                fatal_conflicts.append({
                    "notification_id": identity[0], "release_id": identity[1],
                    "conflict_origin": "existing_artifact",
                    "reason": f"immutable_alert_artifact_unreadable_{type(exc).__name__}",
                })
                continue
            if not isinstance(existing, dict):
                fatal_conflicts.append({
                    "notification_id": identity[0], "release_id": identity[1],
                    "conflict_origin": "existing_artifact",
                    "reason": "immutable_alert_artifact_not_object",
                })
                continue
            existing_content = {name: value for name, value in existing.items() if name != "created_at"}
            proposed_content = {name: value for name, value in artifact.items() if name != "created_at"}
            if existing_content != proposed_content:
                diagnostic = {
                    "notification_id": identity[0], "release_id": identity[1],
                    "conflict_origin": "existing_artifact",
                    "right_projection": provenance,
                    **_identity_conflict(existing, artifact),
                }
                if optional or quarantinable:
                    rows.pop(identity, None)
                    reason = "optional_background_identity_conflict" if optional else "candidate_identity_conflict_quarantined"
                    quarantined_conflicts.append({**diagnostic, "reason": reason})
                else:
                    fatal_conflicts.append(diagnostic)
                continue
            artifact = existing
        relative = f"{ALERT_ARTIFACT_PREFIX}/{filename}"
        staged.append((identity, path, relative, artifact))

    if fatal_conflicts:
        return {
            "schema_version": "1.0",
            "status": "invalid",
            "fatal_alert_conflicts": fatal_conflicts,
            "quarantined_alerts": quarantined_conflicts,
            "quarantined_alert_count": len(quarantined_conflicts),
            "quarantined_alert_reasons": sorted({item.get("reason", "identity_conflict") for item in quarantined_conflicts}),
            "duplicate_projection_count": duplicate_projection_count,
        }

    with tempfile.TemporaryDirectory(prefix=".alert-projections-", dir=alert_dir.parent) as temporary_root:
        temporary_directory = Path(temporary_root)
        staged_files: list[tuple[tuple[str, str], Path, str, Path, dict[str, Any]]] = []
        for index_number, (identity, path, relative, artifact) in enumerate(staged):
            temporary_path = temporary_directory / f"{index_number}.json"
            temporary_path.write_bytes(json.dumps(artifact, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
            staged_files.append((identity, path, relative, temporary_path, artifact))
        for identity, path, relative, temporary_path, artifact in staged_files:
            if not path.exists():
                os.replace(temporary_path, path)
            digest = sha256_file(path)
            rows[identity] = {
                "notification_id": identity[0],
                "release_id": identity[1],
                "snapshot_id": artifact.get("snapshot_id"),
                "observation_id": artifact.get("observation_id"),
                "canonical_content_hash": artifact.get("canonical_content_hash"),
                "canonical_hash_version": artifact.get("canonical_hash_version"),
                "path": relative,
                "sha256": digest,
                "created_at": artifact.get("created_at") or created_at,
            }
            resolved[relative] = path
            hashes[relative] = digest
    raw_release_time = str(market.get("generated_at") or created_at)
    try:
        release_time = datetime.fromisoformat(raw_release_time.replace("Z", "+00:00"))
    except ValueError:
        release_time = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    release_time = release_time.replace(tzinfo=UTC) if release_time.tzinfo is None else release_time.astimezone(UTC)
    cutoff = release_time - timedelta(days=ALERT_RETENTION_DAYS)

    def is_recent(item: dict[str, Any]) -> bool:
        value = str(item.get("created_at") or "").strip()
        if not value:
            return True
        try:
            created = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return True
        created = created.replace(tzinfo=UTC) if created.tzinfo is None else created.astimezone(UTC)
        return created >= cutoff

    ordered = sorted(rows.values(), key=lambda item: str(item.get("created_at") or ""), reverse=True)
    recent = [item for item in ordered if is_recent(item)]
    older = [item for item in ordered if not is_recent(item)]
    indexed_alerts: list[dict[str, Any]] = [
        *recent,
        *older[:max(0, MAX_ALERT_INDEX_ROWS - len(recent))],
    ]
    index: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_at": release_time.isoformat(),
        # Every recent immutable alert remains addressable for the policy
        # retention window; the cap applies only to older history.
        "alerts": indexed_alerts,
    }
    _write_normalized_artifact(index_path, index)
    resolved[ALERT_INDEX_NAME] = index_path
    hashes[ALERT_INDEX_NAME] = sha256_file(index_path)

    lookup_dir = root / "site" / "data" / ALERT_ARTIFACT_PREFIX / "index"
    lookup_rows = sorted(
        indexed_alerts,
        key=lambda item: (str(item.get("notification_id") or ""), str(item.get("release_id") or "")),
    )

    def write_lookup_node(prefix: str, selected: list[dict[str, Any]]) -> dict[str, Any]:
        lookup: dict[str, Any] = {
            "schema_version": "1.0",
            "prefix": prefix,
            "rows": selected,
        }
        encoded = _canonical_json(lookup) + b"\n"
        if len(encoded) > ALERT_LOOKUP_NODE_MAX_BYTES:
            if len(prefix) >= 64:
                raise ValueError("alert lookup shard exceeds maximum size")
            groups: dict[str, list[dict[str, Any]]] = {}
            for row in selected:
                identity = f"{row.get('notification_id') or ''}\n{row.get('release_id') or ''}"
                digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
                if not digest.startswith(prefix):
                    raise ValueError("alert lookup row prefix mismatch")
                groups.setdefault(digest[len(prefix)], []).append(row)
            children = {
                digit: write_lookup_node(prefix + digit, group)
                for digit, group in sorted(groups.items())
            }
            lookup = {"schema_version": "1.0", "prefix": prefix, "children": children}
            encoded = _canonical_json(lookup) + b"\n"
            if len(encoded) > ALERT_LOOKUP_NODE_MAX_BYTES:
                raise ValueError("alert lookup index node exceeds maximum size")
        lookup_dir.mkdir(parents=True, exist_ok=True)
        node_name = f"node-{prefix or 'root'}.json"
        path = lookup_dir / node_name
        path.write_bytes(encoded)
        relative = f"{ALERT_ARTIFACT_PREFIX}/index/{node_name}"
        digest = sha256_file(path)
        resolved[relative] = path
        hashes[relative] = digest
        return {"path": relative, "sha256": digest}

    root_node = write_lookup_node("", lookup_rows)
    root_descriptor = {
        "schema_version": "1.0",
        "key": "sha256(notification_id + newline + release_id)",
        **root_node,
    }
    lookup_root_path = root / "site" / "data" / ALERT_LOOKUP_NAME
    _write_normalized_artifact(lookup_root_path, root_descriptor)
    resolved[ALERT_LOOKUP_NAME] = lookup_root_path
    hashes[ALERT_LOOKUP_NAME] = sha256_file(lookup_root_path)
    return {
        **root_descriptor,
        "status": "ready_with_quarantine" if quarantined_conflicts else "ready",
        "quarantined_alerts": quarantined_conflicts,
        "quarantined_alert_count": len(quarantined_conflicts),
        "quarantined_alert_reasons": sorted({item.get("reason", "identity_conflict") for item in quarantined_conflicts}),
        "fatal_alert_conflicts": [],
        "duplicate_projection_count": duplicate_projection_count,
    }


def _creator_identity_hash(
    creator_artifact: dict[str, Any] | None,
    creator_records: list[dict[str, Any]] | None,
) -> str | None:
    """Hash creator content before derived release lineage is attached."""
    if creator_records is not None:
        material: Any = creator_records
    elif isinstance(creator_artifact, dict):
        material = {
            key: value
            for key, value in creator_artifact.items()
            if key
            not in {
                "release_id",
                "parent_release_id",
                "creator_release_id",
                "generated_at",
                "validation_errors",
                "status",
                "artifact_hash",
            }
        }
    else:
        return None
    return hashlib.sha256(_canonical_json(material)).hexdigest()


def _active_creator_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep retired or unknown Creator mail out of new release identity."""
    from src.creator_provider_registry import creator_ids

    active_ids = set(creator_ids(enabled_only=True))
    return [
        record
        for record in records
        if isinstance(record, dict)
        and str(record.get("creator_id") or record.get("content_origin") or "").strip().casefold() in active_ids
    ]


def content_snapshot_id(value: dict[str, Any], prefix: str) -> str:
    """Return a deterministic ID for a normalized artifact payload."""
    existing = str(value.get("snapshot_id") or "").strip()
    if len(existing) >= 8:
        return existing
    digest = hashlib.sha256(_canonical_json(value)).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _reconcile_news_health(document: dict[str, Any]) -> dict[str, Any]:
    """Bind provider availability to the final stories at the release boundary."""
    markets = document.get("markets")
    if not isinstance(markets, dict):
        return document
    failure_states = {
        "failed", "rate_limited", "parse_failed", "provider_failed",
        "scan_failed", "configuration_missing", "configuration_required", "critical",
    }
    for market, payload in markets.items():
        if not isinstance(payload, dict):
            continue
        # New releases keep the public ranking under ``intelligence``.  The
        # top-level stories list is a legacy projection and may still contain
        # fetched or diagnostic rows.  Keep the fallback so older releases
        # remain readable without weakening the release-bound gate.
        intelligence = payload.get("intelligence")
        if isinstance(intelligence, dict) and isinstance(intelligence.get("stories"), list):
            stories = [item for item in intelligence["stories"] if isinstance(item, dict)]
        else:
            stories = [item for item in (payload.get("stories") or []) if isinstance(item, dict)]
        accepted: dict[str, int] = {}
        for story in stories:
            provider = str(story.get("provider") or "unknown")
            accepted[provider] = accepted.get(provider, 0) + 1
        rows = payload.get("source_health")
        if not isinstance(rows, list):
            continue
        failures = 0
        successes = 0
        for row in rows:
            if not isinstance(row, dict) or str(row.get("key") or "") == f"news_{market}":
                continue
            provider = str(row.get("provider") or "unknown")
            raw = row.get("raw_item_count", row.get("item_count", 0))
            try:
                raw_count = max(0, int(raw or 0))
            except (TypeError, ValueError):
                raw_count = 0
            filtered = accepted.get(provider, 0)
            row["raw_item_count"] = raw_count
            row["filtered_item_count"] = filtered
            row["item_count"] = filtered
            if raw_count > 0 and filtered == 0 and row.get("status") == "healthy":
                row["status"] = "no_event"
                row["data_gap"] = "filtered_no_market_match"
            status = str(row.get("status") or "").casefold()
            if status in failure_states:
                failures += 1
            elif status in {"healthy", "no_event", "stale"}:
                successes += 1
        if stories:
            payload["status"] = "ready"
            payload["collection_state"] = "degraded" if failures else "ready"
        elif failures:
            payload["status"] = "no_event"
            payload["collection_state"] = "degraded" if successes else "source_failed"
        else:
            payload["status"] = "no_event"
            payload["collection_state"] = "no_event"
        payload["source_failure_count"] = failures
        summary = payload.get("scan_summary")
        if isinstance(summary, dict):
            summary["failed_provider_count"] = failures
            summary["successful_provider_count"] = successes
            summary["ranked_story_count"] = len(stories)
    return document


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _external_observation_metadata(market: dict[str, Any]) -> dict[str, Any] | None:
    """Return deterministic lineage for sanitized external observations."""
    rows = market.get("external_observations")
    if not isinstance(rows, list):
        return None
    identities: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        observation_id = str(row.get("observation_id") or "").strip()
        source = str(row.get("source") or row.get("content_origin") or "").strip().casefold()
        if observation_id:
            identities.append({"observation_id": observation_id, "source": source})
    identities.sort(key=lambda item: (item["observation_id"], item["source"]))
    return {
        "count": len(identities),
        "observation_ids_hash": hashlib.sha256(_canonical_json(identities)).hexdigest(),
        "sources": sorted({item["source"] for item in identities if item["source"]}),
        "status": "ready" if identities else "no_event",
    }


def _read_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"missing artifact: {path.as_posix()}"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"invalid artifact {path.as_posix()}: {type(exc).__name__}"
    if not isinstance(value, dict):
        return None, f"artifact must be an object: {path.as_posix()}"
    return value, None


def _source_label_from_quote(quote: dict[str, Any]) -> str | None:
    """Return a provider label only when the payload gives unambiguous evidence.

    Older snapshots occasionally carried ``source_label=Yahoo`` next to a TPEx
    URL.  This is a representational defect, not a reason to discard the
    quote; canonicalising it here keeps the release contract fail-closed while
    preserving the original source URL and timestamp.
    """
    quote_source = str(quote.get("quote_source") or "").lower()
    parsed_host = (urlparse(str(quote.get("source_url") or "")).hostname or "").lower().removeprefix("www.")
    # The URL is the strongest provenance evidence.  Older snapshots can
    # carry a stale source_domain/label from a previous fallback provider;
    # allowing those fields to override the URL creates invalid releases.
    if parsed_host:
        if "tpex.org.tw" in parsed_host:
            return "TPEx"
        if "twse.com.tw" in parsed_host:
            return "TWSE"
        if "taifex.com.tw" in parsed_host:
            return "TAIFEX"
        if parsed_host == "yahoo.com" or parsed_host.endswith(".yahoo.com"):
            return "Yahoo"
    source_domain = str(quote.get("source_domain") or "").lower().removeprefix("www.")
    if "tpex.org.tw" in source_domain or "tpex" in quote_source:
        return "TPEx"
    if "twse.com.tw" in source_domain or "twse" in quote_source:
        return "TWSE"
    if "taifex.com.tw" in source_domain or "taifex" in quote_source:
        return "TAIFEX"
    if source_domain == "yahoo.com" or source_domain.endswith(".yahoo.com"):
        return "Yahoo"
    if "yahoo" in quote_source:
        return "Yahoo"
    return None


def _date_only(value: Any) -> str:
    try:
        return str(value or "").replace("Z", "+00:00")[:10]
    except Exception:
        return ""


def _normalize_market(value: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    for collection in ("indices", "quotes"):
        rows = value.get(collection)
        if not isinstance(rows, list):
            continue
        for index, quote in enumerate(rows):
            if not isinstance(quote, dict):
                continue
            provider = _source_label_from_quote(quote)
            parsed_host = (urlparse(str(quote.get("source_url") or "")).hostname or "").lower().removeprefix("www.")
            if parsed_host and str(quote.get("source_domain") or "").strip().lower() != parsed_host:
                quote["source_domain"] = parsed_host
                notes.append(f"{collection}[{index}].source_domain={parsed_host}")
            if provider and str(quote.get("source_label") or "").strip().lower() != provider.lower():
                quote["source_label"] = provider
                notes.append(f"{collection}[{index}].source_label={provider}")
            if provider and str(quote.get("quote_source") or "").strip().lower().find(provider.lower()) < 0:
                quote["quote_source"] = f"{provider} public quote"
                notes.append(f"{collection}[{index}].quote_source={provider}")
            # Legacy snapshots can retain a current timestamp from a source
            # replaced by a stale fallback. Keep the card visible, but never
            # publish the contradictory combination as live or alertable.
            if quote.get("stale_used") is True and str(quote.get("freshness") or "").lower() == "live":
                quote["freshness"] = "recent_close"
                quote["alert_eligible"] = False
                notes.append(f"{collection}[{index}].freshness=recent_close_for_stale_used")
            technical = quote.get("technical_context")
            quote_date = _date_only(quote.get("quote_date") or quote.get("published_at") or quote.get("quote_time"))
            technical_date = _date_only(technical.get("as_of")) if isinstance(technical, dict) else ""
            if technical_date and quote_date and technical_date < quote_date and quote.get("technical_context_stale") is not True:
                quote["technical_context_stale"] = True
                notes.append(f"{collection}[{index}].technical_context_stale=true")
    return notes


def _optional_observability_source(source: dict[str, Any]) -> bool:
    key = str(source.get("key") or "").strip().casefold()
    role = str(source.get("role") or "").strip().casefold()
    return role == "optional" or key == "external_financialjuice" or key.startswith("creator_")


def _observability_schema_errors(document: dict[str, Any], index: int) -> list[str]:
    marker = f"$.sources[{index}].observability"
    return [
        error for error in validate_source_health(document)
        if error.startswith("schema:") and marker in error
    ]


def _normalize_optional_observability(value: dict[str, Any]) -> list[str]:
    """Canonicalize optional health telemetry and quarantine only its errors."""
    health = value.get("source_health")
    if not isinstance(health, dict):
        return []
    sources = health.get("sources")
    if not isinstance(sources, list):
        return []
    notes: list[str] = []
    for index, source in enumerate(sources):
        if not isinstance(source, dict) or not _optional_observability_source(source):
            continue
        if "observability" not in source:
            continue
        source_key = str(source.get("key") or "").strip().casefold()
        if source_key == "external_financialjuice":
            normalized, aliases = normalize_external_observability(source.get("observability"))
            allowed_fields = EXTERNAL_OBSERVABILITY_FIELDS
        elif isinstance(source.get("observability"), dict):
            normalized, aliases = dict(source["observability"]), []
            allowed_fields = CREATOR_OBSERVABILITY_FIELDS
        else:
            normalized, aliases = None, ["observability_not_object"]
            allowed_fields = CREATOR_OBSERVABILITY_FIELDS
        for alias_note in aliases:
            notes.append(f"source_health.sources[{index}].observability.{alias_note}")
        if normalized is None:
            source.pop("observability", None)
            source["observability_contract_status"] = "isolated"
            source["observability_contract_errors"] = ["observability_not_object"]
            _append_observability_issue(source)
            notes.append(f"source_health.sources[{index}].observability=isolated")
            continue
        source["observability"] = normalized
        schema_errors = _observability_schema_errors(health, index)
        if not schema_errors:
            continue
        unknown_fields = sorted(set(normalized) - allowed_fields)
        source.pop("observability", None)
        source["observability_contract_status"] = "isolated"
        source["observability_contract_errors"] = [
            "unknown_observability_field" if unknown_fields else "observability_schema_invalid"
        ]
        source["observability_contract_fields"] = unknown_fields
        _append_observability_issue(source)
        notes.append(
            f"source_health.sources[{index}].observability=isolated"
            f" ({source['observability_contract_errors'][0]})"
        )
    return notes


def _append_observability_issue(source: dict[str, Any]) -> None:
    issues = source.get("issues")
    if not isinstance(issues, list):
        issues = []
    if "optional_observability_contract_invalid" not in issues:
        issues.append("optional_observability_contract_invalid")
    source["issues"] = issues


def _gap_count(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and value.is_integer():
        return max(0, int(value))
    if isinstance(value, dict):
        numbers = [int(item) for item in value.values() if isinstance(item, (int, float)) and not isinstance(item, bool)]
        return max(0, sum(numbers)) if numbers else None
    return None


def _normalize_research(value: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    sources = value.get("sources")
    if not isinstance(sources, list):
        return notes
    for index, source in enumerate(sources):
        if not isinstance(source, dict):
            continue
        visible = source.get("visible_candidates", source.get("candidates"))
        if "visible_candidates" not in source and "candidates" in source:
            source["visible_candidates"] = visible
            notes.append(f"sources[{index}].visible_candidates=legacy candidates")
        if "candidates" not in source and "visible_candidates" in source:
            source["candidates"] = visible
            notes.append(f"sources[{index}].candidates=visible_candidates")
        gaps = _gap_count(source.get("data_gap_counts"))
        if gaps is not None and source.get("data_gap_counts") != gaps:
            source["data_gap_counts"] = gaps
            notes.append(f"sources[{index}].data_gap_counts=integer")

        # A scan summary and its published rows are produced by separate
        # steps.  If the row file is interrupted or replaced, an old summary
        # can still claim formal candidates that are not present in this
        # release.  Do not let that contradiction block every subsequent
        # release (and leave the Mini App showing an older snapshot).  Keep
        # the release usable, but downgrade the source to an explicit data
        # gap and suppress the unproven counts.
        visible_count = _gap_count(visible)
        count_mismatch = False
        for field in ("formal_candidates", "observation_candidates", "formal_candidate_count", "observation_candidate_count"):
            count = _gap_count(source.get(field))
            if count is not None and visible_count is not None and count > visible_count:
                source[field] = 0
                notes.append(f"sources[{index}].{field}=0 (exceeds visible_candidates)")
                count_mismatch = True
        if count_mismatch:
            # A summary that claims completion while its published rows are
            # empty is not a complete scan.  Normalize the machine-readable
            # state together with the candidate counts so the release can
            # remain usable without violating the complete-scan invariant.
            if source.get("scan_state") == "complete":
                source["scan_state"] = "building"
                notes.append(f"sources[{index}].scan_state=building (count mismatch)")
            source["candidate_state"] = "data_gap"
            source["blocking_reason"] = (
                "published candidate rows do not support the scan summary counts; "
                "awaiting a complete research scan"
            )
            source["data_gap_counts"] = max(gaps or 0, 1)
            notes.append(f"sources[{index}].candidate_state=data_gap (count mismatch)")
        if source.get("candidate_state") is None:
            scan_state = str(source.get("scan_state") or "")
            unavailable = source.get("data_unavailable") is True or source.get("data_gap") is True
            if scan_state == "building":
                state = "building"
            elif scan_state == "failed":
                state = "failed"
            elif unavailable or (gaps is not None and gaps > 0):
                state = "data_gap"
            elif isinstance(visible, int) and visible > 0:
                state = "available"
            else:
                state = "no_candidates"
            source["candidate_state"] = state
            notes.append(f"sources[{index}].candidate_state={state}")
    return notes


def _normalize_artifacts(loaded: dict[str, dict[str, Any]]) -> list[str]:
    """Repair legacy representational fields before hashing and auditing.

    This does not invent quotes, candidates, timestamps, or event confirmations;
    unresolved quality problems remain validation errors.
    """
    notes: list[str] = []
    market = loaded.get("market.json")
    if market:
        notes.extend(f"market: {item}" for item in _normalize_market(market))
        notes.extend(f"market: {item}" for item in _normalize_optional_observability(market))
    research = loaded.get("research-report.json")
    if research:
        notes.extend(f"research: {item}" for item in _normalize_research(research))
        if not str(research.get("snapshot_id") or "").strip():
            research["snapshot_id"] = content_snapshot_id(research, "research")
            notes.append("research: snapshot_id=deterministic")
    events = loaded.get("event-ledger.json")
    if events:
        sanitized_events, provenance_notes = sanitize_event_ledger_document(events)
        loaded["event-ledger.json"] = sanitized_events
        notes.extend(provenance_notes)
        events = sanitized_events
    if events and not str(events.get("snapshot_id") or "").strip():
        events["snapshot_id"] = content_snapshot_id(events, "event")
        notes.append("events: snapshot_id=deterministic")
    return notes


def _write_normalized_artifact(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.normalize.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    replace_with_retry(temporary, path)


def _write_immutable_alert_artifact(path: Path, value: dict[str, Any]) -> dict[str, Any]:
    """Preserve byte-identical release-bound alert content on deterministic rebuilds."""
    if not path.exists():
        _write_normalized_artifact(path, value)
        return value
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("immutable alert artifact cannot be read") from exc
    if not isinstance(existing, dict):
        raise ValueError("immutable alert artifact is not an object")
    existing_content = {key: item for key, item in existing.items() if key != "created_at"}
    proposed_content = {key: item for key, item in value.items() if key != "created_at"}
    if existing_content != proposed_content:
        raise ValueError("immutable alert artifact identity conflict")
    return existing


def build_release_manifest(
    *,
    root: Path | str = Path("."),
    output: Path | str = Path("site/data/release-manifest.json"),
    policy_version: str | None = None,
    artifacts: dict[str, Path] | None = None,
    require_production_research: bool = False,
    allow_stale_research: bool = False,
    research_fallback_reason: str | None = None,
    max_research_age_hours: float = 24.0,
    creator_artifact: dict[str, Any] | None = None,
    creator_public_artifact: dict[str, Any] | None = None,
    creator_records: list[dict[str, Any]] | None = None,
    creator_morning_batch: bool = False,
    morning_yahoo_article_ids: bool = False,
) -> dict[str, Any]:
    """Build a manifest without fabricating readiness.

    Missing or contract-invalid files produce ``status=invalid``.  This is
    intentional: the public UI can explain an incomplete release instead of
    silently mixing an old file with a new one.
    """
    root = Path(root)
    if creator_records is not None:
        # The canonical registry is the source of truth for new Creator data.
        # Filtering before release hashing prevents retired mail from creating
        # a new public release even when an old ingress file is replayed.
        creator_records = _active_creator_records(creator_records)
    selected = artifacts or DEFAULT_ARTIFACTS
    resolved = {name: (root / path) for name, path in selected.items()}
    loaded: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    hashes: dict[str, str] = {}
    for name, path in resolved.items():
        value, error = _read_object(path)
        if error:
            errors.append(error)
            continue
        assert value is not None
        loaded[name] = value

    # Routine market/event publishers must remain available when the bounded
    # research scan is incomplete.  Convert that artifact into an explicit
    # stale fallback before hashing it, so the release is internally
    # consistent and the UI can hide candidates instead of silently treating
    # partial research as live.  Strict production callers do not opt into
    # this path unless ``allow_stale_research`` is explicitly set.
    research_candidate = loaded.get("research-report.json")
    fallback_applied = False
    fallback_reason = None
    if allow_stale_research and research_candidate:
        research_errors = production_research_contract_errors(research_candidate)
        if research_errors:
            reason = research_fallback_reason or "; ".join(research_errors)
            loaded["research-report.json"] = mark_stale_research_fallback(
                research_candidate,
                reason,
            )
            fallback_applied = True
            fallback_reason = reason

    normalization_notes = _normalize_artifacts(loaded)
    financialjuice_boundary: dict[str, Any] = {
        "status": "ready",
        "alert_projection_status": "ready",
        "quarantined_alert_count": 0,
        "quarantined_alert_reasons": [],
        "quarantined_summary_versions": [],
        "fatal_alert_contract_errors": [],
    }
    if isinstance(loaded.get("market.json"), dict):
        # Defense in depth for restored or legacy snapshots.  The scheduled
        # producer applies the same boundary, but manifest construction must
        # never project an explicitly suppressed incomplete FJ row into an
        # immutable public alert.
        market_candidate = loaded["market.json"]
        financialjuice_boundary = apply_financialjuice_release_boundary(market_candidate)
        attach_financialjuice_release_diagnostic(market_candidate, financialjuice_boundary)
        if financialjuice_boundary["fatal_alert_contract_errors"]:
            errors.extend(financialjuice_boundary["fatal_alert_contract_errors"])
        if financialjuice_boundary["quarantined_alert_count"]:
            normalization_notes.append(
                "market: optional_fj_alert_quarantined="
                + str(financialjuice_boundary["quarantined_alert_count"])
            )
        contract = validate_financialjuice_release(market_candidate)
        if not contract["ok"]:
            errors.extend("financialjuice_release_contract:" + error for error in contract["errors"])
        contract.update(financialjuice_boundary)
        market_candidate["financialjuice_release_contract"] = contract
    # Publish source health after legacy normalization so its bound market
    # snapshot ID always points at the exact bytes used by the release.
    market = loaded.get("market.json")
    market_document: dict[str, Any] = market if isinstance(market, dict) else {}
    market_health = market_document.get("source_health")
    if (
        isinstance(market_health, dict)
        and {"status", "sources", "event_scan"}.issubset(market_health)
    ):
        source_health_path = root / "site" / "data" / SOURCE_HEALTH_ARTIFACT
        market_id = content_snapshot_id(market_document, "market")
        source_health = {
            "schema_version": "1.0",
            "snapshot_id": f"{market_id}-health",
            "market_snapshot_id": market_id,
            "generated_at": market_document.get("generated_at"),
            "source_health": market_health,
        }
        try:
            _write_normalized_artifact(source_health_path, source_health)
            resolved[SOURCE_HEALTH_ARTIFACT] = source_health_path
            loaded[SOURCE_HEALTH_ARTIFACT] = source_health
        except OSError as exc:
            errors.append(f"cannot persist source health artifact {source_health_path.as_posix()}: {type(exc).__name__}")
    for name, value in loaded.items():
        path = resolved[name]
        try:
            _write_normalized_artifact(path, value)
            hashes[name] = sha256_file(path)
        except OSError as exc:
            errors.append(f"cannot persist/hash artifact {path.as_posix()}: {type(exc).__name__}")

    market = loaded.get("market.json", {})
    research = loaded.get("research-report.json", {})
    events = loaded.get("event-ledger.json", {})
    backtest_contract = research.get("backtest_release_contract") if isinstance(research, dict) else None
    if not isinstance(backtest_contract, dict):
        backtest_contract = {}
    backtest_release = backtest_contract.get("backtest_release")
    backtest_state = backtest_contract.get("publication_state")
    if backtest_state not in {"ready", "blocked"}:
        backtest_state = "unavailable"
    registry = backtest_contract.get("strategy_registry")
    if not isinstance(registry, list):
        registry = []
    market_id = content_snapshot_id(market, "market") if market else ""
    research_id = content_snapshot_id(research, "research") if research else ""
    event_id = content_snapshot_id(events, "event") if events else ""
    external_metadata = _external_observation_metadata(market)
    # News is an additive, fail-soft artifact.  Keep it content-addressed to
    # the same market snapshot so Pages cannot accidentally combine a new
    # headline list with an older quote release.  Legacy market artifacts
    # without the canonical intelligence payload remain valid and simply do
    # not advertise a separate news artifact.
    news_payload = market.get("news") if isinstance(market, dict) else None
    news_artifact = news_payload.get("intelligence") if isinstance(news_payload, dict) else None
    news_snapshot_id: str | None = None
    news_status = "not_available"
    if isinstance(news_artifact, dict) and isinstance(news_artifact.get("stories"), list):
        news_artifact = {
            **news_artifact,
            "market_snapshot_id": market_id,
            "snapshot_id": content_snapshot_id(news_artifact, "news"),
        }
    elif isinstance(news_artifact, dict) and any(isinstance(value, dict) for value in news_artifact.values()):
        registry = news_payload.get("provider_registry", []) if isinstance(news_payload, dict) else []
        news_markets = news_artifact
        news_artifact = {
            "schema_version": "1.0",
            "market_snapshot_id": market_id,
            "snapshot_id": content_snapshot_id({"markets": news_markets}, "news"),
            "provider_registry": registry,
            "markets": news_markets,
            "status": "ready" if any(
                isinstance(value, dict) and value.get("status") == "ready"
                for value in news_markets.values()
            ) else "no_event",
        }
    if isinstance(news_artifact, dict):
        news_artifact = _reconcile_news_health(news_artifact)
        news_snapshot_id = str(news_artifact["snapshot_id"])
        news_status = "ready" if news_artifact.get("status") in {"ready", "no_event"} else "unavailable"
        news_path = root / "site" / "data" / "news.json"
        try:
            from src.artifact_contract import validate_news_release

            errors.extend(validate_news_release(news_artifact))
            _write_normalized_artifact(news_path, news_artifact)
            resolved["news.json"] = news_path
            loaded["news.json"] = news_artifact
            hashes["news.json"] = sha256_file(news_path)
        except OSError as exc:
            errors.append(f"cannot persist/hash news artifact {news_path.as_posix()}: {type(exc).__name__}")
    creator_input_hash = _creator_identity_hash(creator_artifact, creator_records)
    policy = str(policy_version or os.getenv("POLICY_VERSION") or "2026.08")
    created_at = datetime.now(UTC).isoformat()
    release_material = {
        "market_snapshot_id": market_id,
        "research_snapshot_id": research_id,
        "event_snapshot_id": event_id,
        "backtest_release": backtest_release,
        "backtest_publication_state": backtest_state,
        "strategy_registry": registry,
        "artifact_hashes": hashes,
        "policy_version": policy,
    }
    briefing = market.get("briefing") if isinstance(market, dict) else None
    use_morning_article_ids = (
        morning_yahoo_article_ids and isinstance(briefing, dict) and briefing.get("slot") == "morning"
    )
    if use_morning_article_ids:
        release_material["morning_article_identity"] = YAHOO_ARTICLE_IDENTITY_VERSION
    if creator_input_hash:
        release_material["creator_input_hash"] = creator_input_hash
    if external_metadata is not None:
        release_material["external_observation_ids_hash"] = external_metadata["observation_ids_hash"]
    release_id = f"release-{hashlib.sha256(_canonical_json(release_material)).hexdigest()[:16]}"
    # Alert details are immutable per release and indexed separately from the
    # core release identity.  Keeping them out of ``release_material`` avoids
    # a circular hash (the artifact itself carries its release_id), while the
    # resulting paths/hashes are still covered by the manifest gate.
    alert_lookup_descriptor: dict[str, Any] | None = None
    alert_projection_diagnostics: dict[str, Any] = {
        "schema_version": "release-alert-projection-v1",
        "status": financialjuice_boundary["alert_projection_status"],
        "quarantined_alerts": [],
        "fatal_alert_conflicts": [],
        "duplicate_projection_count": 0,
    }
    if not financialjuice_boundary["fatal_alert_contract_errors"]:
        alert_lookup_descriptor = _publish_alert_artifacts(
            root=root, market=market, release_id=release_id, created_at=created_at,
            resolved=resolved, hashes=hashes, morning_yahoo_article_ids=use_morning_article_ids,
        )
        alert_projection_diagnostics.update({
            key: value
            for key, value in alert_lookup_descriptor.items()
            if key in {
                "status", "quarantined_alerts", "quarantined_alert_count",
                "quarantined_alert_reasons", "fatal_alert_conflicts", "duplicate_projection_count",
            }
        })
        fatal_conflicts = alert_projection_diagnostics.get("fatal_alert_conflicts")
        if isinstance(fatal_conflicts, list):
            errors.extend(
                "alert_projection_identity_conflict:" + str(item.get("notification_id") or "unknown")
                for item in fatal_conflicts if isinstance(item, dict)
            )
    if creator_artifact is None and creator_records is not None:
        # Records are expected to be sanitized at ingress. The pipeline still
        # rechecks privacy/source rules before writing a public artifact.
        from src.creator_intelligence_pipeline import build_creator_intelligence_release

        creator_result = build_creator_intelligence_release(
            creator_records,
            parent_manifest={
                "release_id": release_id,
                "market_snapshot_id": market_id,
                "research_snapshot_id": research_id,
                "event_snapshot_id": event_id,
            },
            # Pass the actual release-bound snapshots into the canonical
            # correlation stage.  Passing IDs alone made the public Creator
            # artifact look lineage-bound while every episode correlation
            # reported ``market_snapshot_missing`` and could not compare
            # explicit tickers/sectors.  The source artifacts are already
            # sanitized and are the same objects used by the release gate.
            market_snapshot=market,
            research_snapshot=research,
            event_snapshot=events,
            # The scheduled morning lane must bind its deterministic 10:30
            # cutoff to the exact market snapshot being released.  Other
            # refreshes intentionally omit the batch so historical reviewed
            # records cannot be presented as a current morning digest.
            batch_as_of=market.get("generated_at") if creator_morning_batch and isinstance(market, dict) else None,
        )
        if creator_result.get("accepted_count", 0) > 0:
            creator_artifact = creator_result["artifact"]
            creator_public_artifact = creator_result.get("public_artifact")
    creator_hash = hashlib.sha256(_canonical_json(creator_artifact)).hexdigest() if isinstance(creator_artifact, dict) else None
    creator_errors = (
        validate_creator_release(creator_artifact, parent_manifest={
            "release_id": release_id,
            "market_snapshot_id": market_id,
            "event_snapshot_id": event_id,
            "research_snapshot_id": research_id,
        })
        if isinstance(creator_artifact, dict)
        else []
    )
    creator_status = "ready" if isinstance(creator_artifact, dict) and not creator_errors else ("unavailable" if isinstance(creator_artifact, dict) else "not_available")
    creator_path: Path | None = None
    if isinstance(creator_artifact, dict):
        creator_path = root / "site" / "data" / "creator-release.json"
        try:
            _write_normalized_artifact(creator_path, creator_artifact)
            resolved["creator-release.json"] = creator_path
            loaded["creator-release.json"] = creator_artifact
            hashes["creator-release.json"] = sha256_file(creator_path)
        except OSError as exc:
            errors.append(f"cannot persist/hash artifact {creator_path.as_posix()}: {type(exc).__name__}")
    creator_public_errors: list[str] = []
    creator_public_hash: str | None = None
    creator_public_status = "not_available"
    if isinstance(creator_public_artifact, dict):
        creator_public_errors.extend(validate_creator_artifact(creator_public_artifact))
        expected_parent = {
            "parent_release_id": release_id,
            "market_snapshot_id": market_id,
            "research_snapshot_id": research_id,
            "event_snapshot_id": event_id,
        }
        for field, expected in expected_parent.items():
            if str(creator_public_artifact.get(field) or "") != expected:
                creator_public_errors.append(f"creator public artifact {field} mismatch")
        creator_public_status = "ready" if not creator_public_errors and creator_public_artifact.get("status") == "ready" else "unavailable"
        creator_public_path = root / "site" / "data" / "creator-insights.json"
        try:
            _write_normalized_artifact(creator_public_path, creator_public_artifact)
            resolved["creator-insights.json"] = creator_public_path
            loaded["creator-insights.json"] = creator_public_artifact
            creator_public_hash = sha256_file(creator_public_path)
            hashes["creator-insights.json"] = creator_public_hash
        except OSError as exc:
            # Creator Intelligence is an optional public lane.  A malformed
            # or unavailable creator artifact must be represented in its own
            # status fields and must not invalidate an otherwise complete
            # market/research/event release.
            creator_public_errors.append(
                f"cannot persist/hash public creator artifact {creator_public_path.as_posix()}: {type(exc).__name__}"
            )
    # Build the small first-paint projection only after the release identity
    # and current-release immutable alert rows are known.  The bootstrap is
    # intentionally excluded from release_material above to avoid a circular
    # hash; it is still covered by the manifest hash/path boundary below.
    bootstrap_path = root / "site" / "data" / BOOTSTRAP_NAME
    bootstrap_rows: list[dict[str, Any]] = []
    alert_index_path = resolved.get(ALERT_INDEX_NAME)
    if alert_index_path and alert_index_path.is_file():
        try:
            alert_index = json.loads(alert_index_path.read_text(encoding="utf-8"))
            rows = alert_index.get("alerts") if isinstance(alert_index, dict) else []
            if isinstance(rows, list):
                bootstrap_rows = [
                    dict(row) for row in rows
                    if isinstance(row, dict) and str(row.get("release_id") or "") == release_id
                ]
        except (OSError, UnicodeError, json.JSONDecodeError):
            errors.append("cannot read current alert index for bootstrap")
    bootstrap_paths = {
        name: (
            path.relative_to(root / "site").as_posix()
            if path.is_relative_to(root / "site") else path.as_posix()
        )
        for name, path in resolved.items()
    }
    bootstrap = build_bootstrap_snapshot(
        market,
        release_id=release_id,
        created_at=created_at,
        artifact_paths=bootstrap_paths,
        artifact_hashes=hashes,
        alert_index_rows=bootstrap_rows,
        alert_index_coverage="current_release",
    )
    try:
        _write_normalized_artifact(bootstrap_path, bootstrap)
        if bootstrap_path.stat().st_size > BOOTSTRAP_MAX_BYTES:
            errors.append(f"bootstrap artifact exceeds {BOOTSTRAP_MAX_BYTES} bytes")
        resolved[BOOTSTRAP_NAME] = bootstrap_path
        loaded[BOOTSTRAP_NAME] = bootstrap
        hashes[BOOTSTRAP_NAME] = sha256_file(bootstrap_path)
    except OSError as exc:
        errors.append(f"cannot persist/hash bootstrap artifact {bootstrap_path.as_posix()}: {type(exc).__name__}")
    # Do not add optional creator validation errors to the core release
    # errors.  The creator lane is fail-closed independently at delivery time.
    public_paths = {
        name: (path.relative_to(root / "site").as_posix() if path.is_relative_to(root / "site") else path.as_posix())
        for name, path in resolved.items()
    }
    alert_quarantines = alert_projection_diagnostics.get("quarantined_alerts")
    alert_quarantines = alert_quarantines if isinstance(alert_quarantines, list) else []
    alert_projection_fatal = alert_projection_diagnostics.get("fatal_alert_conflicts")
    alert_projection_fatal = alert_projection_fatal if isinstance(alert_projection_fatal, list) else []
    alert_projection_status = (
        "blocked" if alert_projection_fatal
        else "ready_with_quarantine"
        if financialjuice_boundary["quarantined_alert_count"] or alert_quarantines
        else "ready"
    )
    alert_quarantine_reasons = sorted({
        *financialjuice_boundary["quarantined_alert_reasons"],
        *(str(item.get("reason") or "identity_conflict") for item in alert_quarantines if isinstance(item, dict)),
    })
    alert_fatal_errors = sorted({
        *financialjuice_boundary["fatal_alert_contract_errors"],
        *(
            "alert_projection_identity_conflict:" + str(item.get("notification_id") or "unknown")
            for item in alert_projection_fatal if isinstance(item, dict)
        ),
    })
    manifest: dict[str, Any] = {
        "release_id": release_id,
        "created_at": created_at,
        "market_snapshot_id": market_id,
        "research_snapshot_id": research_id,
        "event_snapshot_id": event_id,
        "backtest_release": backtest_release,
        "backtest_publication_state": backtest_state,
        "strategy_registry": registry,
        "policy_version": policy,
        "schema_versions": {
            "market": str(market.get("snapshot_schema_version") or "1.0"),
            "research": str(research.get("schema_version") or "1.0"),
            "events": str(events.get("schema_version") or "1.0"),
            "news": "1.0" if "news.json" in loaded else None,
            "creator_insights": "1.0" if isinstance(creator_public_artifact, dict) else None,
        },
        "artifact_hashes": hashes,
        # Paths are relative to the Pages root so the browser never needs to
        # know the repository checkout layout.
        "artifact_paths": public_paths,
        "bootstrap_artifacts": [BOOTSTRAP_NAME],
        "deep_link_artifacts": [ALERT_INDEX_NAME, "alerts/*"],
        "alert_lookup": alert_lookup_descriptor,
        "deferred_artifacts": sorted(name for name in public_paths if name != BOOTSTRAP_NAME),
        "bootstrap_contract": {
            "schema_version": "1.0",
            "max_bytes": BOOTSTRAP_MAX_BYTES,
            "verified_before_delivery": True,
        },
        "normalization_notes": normalization_notes,
        "research_freshness": "unknown",
        "research_fallback_used": fallback_applied,
        "research_fallback_reason": fallback_reason,
        "creator_release_id": (creator_artifact or {}).get("release_id") if isinstance(creator_artifact, dict) else None,
        "creator_status": creator_status,
        "creator_validation_errors": creator_errors,
        "creator_artifact_hash": creator_hash,
        "creator_input_hash": creator_input_hash,
        "creator_public_status": creator_public_status,
        "creator_public_validation_errors": sorted(set(creator_public_errors)),
        "creator_snapshot_id": (creator_public_artifact or {}).get("snapshot_id") if isinstance(creator_public_artifact, dict) else None,
        "creator_public_artifact_hash": creator_public_hash,
        "alert_projection_status": alert_projection_status,
        "alert_projection_diagnostics": alert_projection_diagnostics,
        "quarantined_alert_count": financialjuice_boundary["quarantined_alert_count"] + len(alert_quarantines),
        "quarantined_alert_reasons": alert_quarantine_reasons,
        "fatal_alert_contract_errors": alert_fatal_errors,
        "news_snapshot_id": news_snapshot_id,
        "news_status": news_status,
        "external_observation_count": external_metadata["count"] if external_metadata is not None else None,
        "external_observation_ids_hash": external_metadata["observation_ids_hash"] if external_metadata is not None else None,
        "external_observation_sources": external_metadata["sources"] if external_metadata is not None else [],
        "external_observation_status": external_metadata["status"] if external_metadata is not None else "not_available",
        "status": "invalid",
    }
    if fallback_applied:
        # A stale report may be retained as an audit/rollback artifact, but it
        # must never be paired with a new market snapshot in a ready release.
        errors.append("stale research fallback cannot produce a ready manifest")
    if not market_id or not research_id or not event_id:
        errors.append("all three snapshot IDs are required")
    if market and research and "event-ledger.json" in loaded:
        errors.extend(
            validate_release(
                market=market,
                research=research,
                events=events,
                manifest={**manifest, "status": "ready"},
            )
        )
        if require_production_research:
            acceptance = validate_production_bundle(
                manifest={**manifest, "status": "ready"},
                market=market,
                research=research,
                events=events,
                require_production_research=True,
            )
            errors.extend(acceptance.errors)
            market_time = _parse_artifact_time(market.get("generated_at"))
            research_time = _parse_artifact_time(research.get("generated_at"))
            if market_time is None or research_time is None:
                errors.append("production release requires market/research generated_at")
            else:
                age_hours = max(0.0, (market_time - research_time).total_seconds() / 3600.0)
                if age_hours > max(0.0, float(max_research_age_hours)):
                    errors.append("research snapshot is older than production freshness window")
                    manifest["research_freshness"] = "stale_fallback"
                else:
                    manifest["research_freshness"] = "fresh"
        elif research:
            # A routine market/event publisher still needs to describe the
            # freshness of a production research snapshot.  Previously this
            # branch always emitted ``unverified`` even when the research
            # artifact was a complete production/full scan.  The resulting
            # ready manifest then failed the downstream delivery gate and
            # made every scheduled brief look stale.  Keep non-production or
            # fallback reports explicitly unverified, but compute the same
            # market-vs-research age used by the strict path whenever the
            # research contract is complete.
            market_time = _parse_artifact_time(market.get("generated_at"))
            research_time = _parse_artifact_time(research.get("generated_at"))
            is_production = (
                research.get("scan_mode") == "production"
                and (
                    research.get("scan_scope") == "full"
                    or research.get("publication_state") == "mixed_strategy"
                )
                and research.get("publish_eligible") is True
                and (
                    research.get("production_eligible") is True
                    or research.get("publication_state") == "mixed_strategy"
                )
                and not fallback_applied
            )
            if is_production and market_time is not None and research_time is not None:
                age_hours = (market_time - research_time).total_seconds() / 3600.0
                if 0 <= age_hours <= max(0.0, float(max_research_age_hours)):
                    manifest["research_freshness"] = "fresh"
                else:
                    manifest["research_freshness"] = "stale_fallback"
            else:
                manifest["research_freshness"] = "unverified"
    manifest["validation_errors"] = sorted(set(errors))
    if not errors:
        manifest["status"] = (
            "ready_with_quarantine"
            if financialjuice_boundary["quarantined_alert_count"] or alert_quarantines
            else "ready"
        )
    return manifest


def _parse_artifact_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def write_release_manifest(manifest: dict[str, Any], output: Path | str) -> None:
    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    replace_with_retry(temporary, destination)


def release_build_result(
    manifest: dict[str, Any] | None, *, started_at: str, failure: BaseException | None = None,
) -> dict[str, Any]:
    """Build the run-bound machine record consumed by workflows and audits."""
    errors = manifest.get("validation_errors", []) if isinstance(manifest, dict) else []
    errors = [str(item)[:200] for item in errors] if isinstance(errors, list) else []
    diagnostics = manifest.get("alert_projection_diagnostics", {}) if isinstance(manifest, dict) else {}
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    fatal_conflicts = diagnostics.get("fatal_alert_conflicts", [])
    quarantined = diagnostics.get("quarantined_alerts", [])
    status = (
        "ready"
        if failure is None and isinstance(manifest, dict) and manifest.get("status") in PUBLISHABLE_RELEASE_STATUSES
        else "failed"
    )
    if failure is not None:
        reason = f"release_manifest_exception_{type(failure).__name__}"
        stage = "release_manifest"
    elif fatal_conflicts:
        first_conflict = fatal_conflicts[0] if isinstance(fatal_conflicts, list) and fatal_conflicts else {}
        reason = str(first_conflict.get("reason") or "alert_projection_identity_conflict")
        stage = "alert_projection"
    elif status != "ready":
        reason = errors[0] if errors else "release_manifest_not_publishable"
        stage = "manifest_validation"
    else:
        reason = ""
        stage = "complete"
    attempt_raw = os.getenv("GITHUB_RUN_ATTEMPT", "")
    try:
        attempt: int | None = int(attempt_raw) if attempt_raw else None
    except ValueError:
        attempt = None
    return {
        "schema_version": "release-build-result-v1",
        "status": status,
        "run_id": os.getenv("GITHUB_RUN_ID", "")[:32],
        "attempt": attempt,
        "workflow_sha": os.getenv("GITHUB_SHA", "")[:40],
        "candidate_release_id": str((manifest or {}).get("release_id") or "")[:100],
        "base_sha": os.getenv("RELEASE_BASE_SHA", os.getenv("DATA_RELEASE_BASE_SHA", ""))[:40],
        "started_at": started_at,
        "finished_at": datetime.now(UTC).isoformat(),
        "failure_stage": stage,
        "first_failure_reason": reason[:240],
        "required_items": {
            name: "ready" if isinstance(manifest, dict) and name in manifest.get("artifact_hashes", {}) else "not_ready"
            for name in ("market.json", "research-report.json", "event-ledger.json")
        },
        "auxiliary_items": {
            "background_alerts": "quarantined" if quarantined else "ready",
            "alert_projection_status": str((manifest or {}).get("alert_projection_status") or "unknown"),
            "quarantined_count": len(quarantined) if isinstance(quarantined, list) else 0,
            "quarantined_alerts": quarantined if isinstance(quarantined, list) else [],
        },
        "fatal_alert_conflicts": fatal_conflicts if isinstance(fatal_conflicts, list) else [],
        "validation_errors": errors[:100],
    }


def write_release_build_result(path: Path | str, result: dict[str, Any]) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    replace_with_retry(temporary, destination)


def verify_release_files(manifest: dict[str, Any], *, root: Path | str = Path(".")) -> list[str]:
    """Verify that every manifest hash still matches the local artifact."""
    root = Path(root)
    errors: list[str] = []
    hashes = manifest.get("artifact_hashes")
    paths = manifest.get("artifact_paths")
    if not isinstance(hashes, dict) or not isinstance(paths, dict):
        return ["manifest artifact hashes/paths are missing"]
    required = ("market.json", "research-report.json", "event-ledger.json")
    for name in required:
        if name not in hashes:
            errors.append(f"manifest hash missing: {name}")
        if name not in paths:
            errors.append(f"manifest path missing: {name}")
    for name, expected in hashes.items():
        raw_path = paths.get(name)
        if not isinstance(raw_path, str):
            errors.append(f"manifest path missing: {name}")
            continue
        if not raw_path.strip():
            errors.append(f"manifest path empty: {name}")
            continue
        path = root / raw_path
        if not path.is_file():
            errors.append(f"artifact missing: {name}")
            continue
        if not isinstance(expected, str) or len(expected) != 64:
            errors.append(f"manifest hash invalid: {name}")
            continue
        try:
            actual = sha256_file(path)
        except OSError as exc:
            errors.append(f"artifact unreadable {name}: {type(exc).__name__}")
            continue
        if actual != str(expected):
            errors.append(f"artifact hash mismatch: {name}")
    return errors


def verify_local_release_bundle(
    *, root: Path | str = Path("."), manifest_path: Path | str = Path("site/data/release-manifest.json"),
) -> list[str]:
    """Fail closed before upload unless this exact local release is coherent."""
    root_path = Path(root)
    path = Path(manifest_path)
    if not path.is_absolute():
        path = root_path / path
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return [f"release manifest unavailable: {type(exc).__name__}"]
    if not isinstance(manifest, dict):
        return ["release manifest is not an object"]
    errors: list[str] = []
    if manifest.get("status") not in PUBLISHABLE_RELEASE_STATUSES:
        errors.append("release manifest is not publishable")
    if not str(manifest.get("release_id") or "").strip():
        errors.append("release identity is missing")
    if manifest.get("validation_errors"):
        errors.append("release manifest contains validation errors")
    errors.extend(verify_release_files(manifest, root=root_path / "site"))
    paths = manifest.get("artifact_paths")
    market_rel = paths.get("market.json") if isinstance(paths, dict) else None
    if isinstance(market_rel, str) and market_rel:
        market_path = root_path / "site" / market_rel
        try:
            market = json.loads(market_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            errors.append(f"market snapshot unavailable: {type(exc).__name__}")
        else:
            if not isinstance(market, dict):
                errors.append("market snapshot is not an object")
            elif content_snapshot_id(market, "market") != str(manifest.get("market_snapshot_id") or ""):
                errors.append("market snapshot identity does not match the manifest")
            else:
                briefing = market.get("briefing")
                if isinstance(briefing, dict):
                    message = str(briefing.get("public_short_message") or "").strip()
                    if briefing.get("notification_eligible") is True and (
                        not message or len(message) > 60 or "..." in message or "…" in message
                    ):
                        errors.append("scheduled public summary violates the message contract")
    return sorted(set(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the public release manifest")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, default=Path("site/data/release-manifest.json"))
    parser.add_argument("--policy-version", default=None)
    parser.add_argument("--require-production-research", action="store_true")
    parser.add_argument("--allow-stale-research", action="store_true")
    parser.add_argument("--research-fallback-reason", default=None)
    parser.add_argument("--max-research-age-hours", type=float, default=24.0)
    parser.add_argument(
        "--creator-records",
        type=Path,
        default=None,
        help="optional JSON array of sanitized public Creator Insight records",
    )
    parser.add_argument(
        "--creator-morning-batch",
        action="store_true",
        help="bind the Creator 10:30 Asia/Taipei batch to the market snapshot timestamp",
    )
    parser.add_argument(
        "--verify-only", action="store_true",
        help="verify an existing manifest and its referenced artifacts without rebuilding",
    )
    parser.add_argument(
        "--morning-yahoo-article-ids", action="store_true",
        help="separate Yahoo background articles in the scheduled morning release without changing notification keys",
    )
    parser.add_argument("--result-output", type=Path, default=None, help="atomic release-build-result-v1 destination")
    args = parser.parse_args()
    if args.verify_only:
        errors = verify_local_release_bundle(root=args.root, manifest_path=args.output)
        for error in errors:
            print(f"release_bundle_error={error}")
        if not errors:
            manifest_path = args.output if args.output.is_absolute() else args.root / args.output
            verified_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            print(f"release_bundle_status={verified_manifest.get('status', 'unknown')}")
            print(f"release_id={verified_manifest.get('release_id', '')}")
            print(f"market_snapshot_id={verified_manifest.get('market_snapshot_id', '')}")
        return 1 if errors else 0
    creator_records: list[dict[str, Any]] | None = None
    if args.creator_records is not None:
        creator_path = args.creator_records.resolve()
        public_root = (args.root / "site").resolve()
        if creator_path.is_relative_to(public_root):
            parser.error("creator records must be outside the public site tree")
        try:
            payload = json.loads(creator_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            parser.error(f"creator records are unreadable: {type(exc).__name__}")
        if isinstance(payload, dict):
            payload = payload.get("records")
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            parser.error("creator records must be a JSON array of objects")
        creator_records = payload
    result_path = args.result_output or (
        Path(os.environ["RELEASE_BUILD_RESULT_PATH"])
        if os.getenv("RELEASE_BUILD_RESULT_PATH") else None
    )
    started_at = datetime.now(UTC).isoformat()
    manifest: dict[str, Any] | None = None
    failure: BaseException | None = None
    try:
        manifest = build_release_manifest(
            root=args.root,
            output=args.output,
            policy_version=args.policy_version,
            require_production_research=args.require_production_research,
            allow_stale_research=args.allow_stale_research,
            research_fallback_reason=args.research_fallback_reason,
            max_research_age_hours=args.max_research_age_hours,
            creator_records=creator_records,
            creator_morning_batch=args.creator_morning_batch,
            morning_yahoo_article_ids=args.morning_yahoo_article_ids,
        )
        write_release_manifest(manifest, args.output)
    except Exception as exc:
        failure = exc
    result = release_build_result(manifest, started_at=started_at, failure=failure)
    if result_path is not None:
        try:
            write_release_build_result(result_path, result)
        except OSError as exc:
            print(f"release_build_result_write_failed={type(exc).__name__}", file=sys.stderr)
            return 1
    if failure is not None:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 1
    assert manifest is not None
    print(json.dumps({
        "status": manifest["status"], "release_id": manifest["release_id"],
        "validation_errors": manifest["validation_errors"],
        "build_result_status": result["status"], "build_result_reason": result["first_failure_reason"],
    }, ensure_ascii=False))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
