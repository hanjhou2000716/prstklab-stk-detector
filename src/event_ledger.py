"""Durable, provider-independent event de-duplication ledger.

GitHub Actions cache keys are useful as a short-lived delivery lock, but they
are not an event history.  This module keeps the durable facts needed to
recognise the same event after a cache eviction or a new deployment.  The
default JSON format is intentionally portable: GitHub Actions can commit it
with the public snapshot and Railway can point ``EVENT_LEDGER_PATH`` at a
persistent volume.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.financialjuice_contract import VENDOR_PRIORITY_THRESHOLD

TRACKING_QUERY_KEYS = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "ref", "ref_src"}
FACT_FIELDS = {
    "person": ("person", "persons", "people", "entities", "actors"),
    "location": ("location", "locations", "place", "places", "regions"),
    "action": ("action", "actions", "event_action", "verbs"),
}

RISK_RANK = {
    "觀察": 0, "持續觀察": 0, "市場待核對": 0, "R0": 0, "R1": 0,
    "高波動": 1, "R2": 1,
    "警戒": 2, "R3": 2,
    "高風險": 3, "R4": 3,
}
DEFAULT_COOLDOWN_SECONDS = 30 * 60
THEME_WINDOW_SECONDS = 2 * 60 * 60
DELIVERY_CLAIM_LEASE_SECONDS = 5 * 60


def _risk_rank(value: Any) -> int:
    normalized = str(value or "").strip()
    return RISK_RANK.get(normalized.upper(), RISK_RANK.get(normalized, 0))


def normalize_source_url(value: Any) -> str:
    """Normalise a public URL without discarding the article identity."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().removeprefix("www.")
    if not host:
        return ""
    port = f":{parts.port}" if parts.port and parts.port not in {80, 443} else ""
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if path != "/":
        path = path.rstrip("/")
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key.lower() not in TRACKING_QUERY_KEYS and not key.lower().startswith("utm_")]
    return urlunsplit((parts.scheme.lower() or "https", host + port, path, urlencode(sorted(query)), ""))


def event_source_url(event: dict[str, Any] | None) -> str:
    """Resolve the verifiable public URL carried by an event.

    Market threshold events keep quote provenance on their nested instrument,
    while news events normally expose it at the top level.  The ledger used
    to inspect only the latter, so a perfectly valid market notification was
    persisted with an empty ``source_url`` and failed the release contract on
    the next write.  This helper only promotes an URL already supplied by the
    producer; it never invents an external source.
    """
    if not isinstance(event, dict):
        return ""
    raw = event.get("source_url") or event.get("url")
    instrument = event.get("instrument")
    if not raw and isinstance(instrument, dict):
        raw = instrument.get("source_url") or instrument.get("url")
    trace = event.get("source_trace")
    if not raw and isinstance(trace, dict):
        raw = trace.get("source_url") or trace.get("url")
    raw_text = str(raw or "").strip()
    # A provider label such as ``FinancialJuice`` is not a URL.  Do not turn
    # it into a made-up HTTPS host merely to satisfy the ledger schema.
    if raw_text and "://" not in raw_text and "." not in raw_text.split("/", 1)[0]:
        return ""
    return normalize_source_url(raw_text)


def source_url_diagnostic(event: dict[str, Any] | None) -> dict[str, Any]:
    """Capture URL shape before validation without persisting credentials or query values."""
    if not isinstance(event, dict):
        return {"present": False, "parse_status": "event_missing"}
    raw: Any = event.get("source_url") or event.get("url")
    instrument = event.get("instrument")
    if not raw and isinstance(instrument, dict):
        raw = instrument.get("source_url") or instrument.get("url")
    trace = event.get("source_trace")
    if not raw and isinstance(trace, dict):
        raw = trace.get("source_url") or trace.get("url")
    raw_text = str(raw or "").strip()
    if not raw_text:
        return {"present": False, "parse_status": "missing"}
    try:
        parsed = urlsplit(raw_text)
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
        query_keys = sorted({
            re.sub(r"[^A-Za-z0-9_.-]", "?", key)[:48]
            for key, _value in parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=100)
        })[:20]
        safe_segments = []
        for segment in parsed.path.split("/"):
            if not segment:
                safe_segments.append("")
            elif (re.fullmatch(r"[A-Za-z0-9._~-]{1,48}", segment)
                  and not re.search(r"(?i)(token|secret|password|signature|session|auth|api[-_]?key)", segment)):
                safe_segments.append(segment)
            else:
                safe_segments.append("[redacted]")
        safe_path = "/".join(safe_segments)[:240]
        secure_shape = parsed.scheme.casefold() == "https" and bool(hostname) and not parsed.username and not parsed.password
        redacted = ""
        if parsed.scheme and hostname:
            authority = f"[{hostname}]" if ":" in hostname else hostname
            if port is not None:
                authority += f":{port}"
            redacted = f"{parsed.scheme.casefold()}://{authority}{safe_path}"
            if parsed.query:
                redacted += f"?[query values redacted; keys={','.join(query_keys)}]"
        return {
            "present": True,
            "parse_status": "parsed" if parsed.scheme and hostname else "invalid_syntax_or_host",
            "secure_shape": secure_shape,
            "scheme": parsed.scheme.casefold()[:16],
            "host": hostname[:200],
            "port": port,
            "credentials_present": bool(parsed.username or parsed.password),
            "path": safe_path,
            "query_keys": query_keys,
            "query_values_redacted": bool(parsed.query),
            "redacted_original": redacted[:500],
        }
    except (TypeError, ValueError):
        # Do not echo malformed raw input: it may contain credentials.
        return {"present": True, "parse_status": "invalid_syntax", "secure_shape": False}


def preflight_event_provenance(event: dict[str, Any] | None) -> dict[str, Any]:
    """Validate all provenance that an event-ledger row would persist.

    Keep this check side-effect free so producers can quarantine one malformed
    row before it contaminates the shared ledger or a release artifact.
    """
    if not isinstance(event, dict):
        return {"ok": False, "reason": "ledger_event_identity_invalid"}
    url_diagnostic = source_url_diagnostic(event)
    try:
        source_url = event_source_url(event)
        source_key = str(event.get("source_key") or event.get("source") or "").strip().casefold()
        if not source_url and source_key == "financialjuice":
            # FJ is a reviewed discovery relay; some mail observations have no
            # article permalink, so retain the established vendor homepage.
            from src.financialjuice_contract import FINANCIALJUICE_SOURCE_URL

            source_url = normalize_source_url(FINANCIALJUICE_SOURCE_URL)
        parsed = urlsplit(source_url)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "ledger_source_url_invalid", "source_url_evidence": url_diagnostic}
    if parsed.scheme != "https" or not parsed.hostname:
        return {"ok": False, "reason": "ledger_source_url_invalid", "source_url_evidence": url_diagnostic}

    sources = event.get("verified_sources") or event.get("sources") or event.get("evidence") or []
    if isinstance(sources, list):
        for source in sources:
            raw_source = source.get("url") if isinstance(source, dict) else source
            if not str(raw_source or "").strip():
                continue
            raw_text = str(raw_source).strip()
            if "://" not in raw_text and "." not in raw_text.split("/", 1)[0]:
                return {"ok": False, "reason": "ledger_verified_source_invalid", "source_url_evidence": url_diagnostic}
            try:
                verified_url = normalize_source_url(raw_source)
                verified = urlsplit(verified_url)
            except (TypeError, ValueError):
                return {"ok": False, "reason": "ledger_verified_source_invalid", "source_url_evidence": url_diagnostic}
            if verified.scheme != "https" or not verified.hostname:
                return {"ok": False, "reason": "ledger_verified_source_invalid"}

    key = canonical_event_key(event)
    if not key or key == "none":
        return {"ok": False, "reason": "ledger_event_identity_invalid", "source_url_evidence": url_diagnostic}
    return {
        "ok": True,
        "event_key": key,
        "source_url": source_url,
        "source_domain": parsed.hostname.lower().removeprefix("www."),
        "source_url_evidence": url_diagnostic,
    }


def _absolute_https_url(value: Any) -> str:
    """Return a trustworthy absolute HTTPS URL without inventing a host."""
    raw = str(value or "").strip()
    if not raw or any(character in raw for character in "\r\n\t"):
        return ""
    try:
        parsed = urlsplit(raw)
        # Accessing ``port`` also validates malformed port syntax.
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return raw


def sanitize_event_record_provenance(record: dict[str, Any]) -> dict[str, Any]:
    """Repair legacy provenance fields while preserving event and delivery history.

    Invalid URL strings are never copied into a new release.  A safe verified
    source can replace an invalid primary URL; otherwise only the provenance
    fields are quarantined.  The canonical key, decisions, reminders and
    delivery history remain untouched.
    """
    sanitized = dict(record)
    original_primary = str(record.get("source_url") or "").strip()
    original_domain = str(record.get("source_domain") or "").strip().lower().removeprefix("www.")
    raw_sources = record.get("verified_sources")
    valid_sources: list[str] = []
    invalid_source_seen = False
    if isinstance(raw_sources, list):
        for item in raw_sources:
            safe = _absolute_https_url(item)
            if safe:
                if safe not in valid_sources:
                    valid_sources.append(safe)
            elif str(item or "").strip():
                invalid_source_seen = True
    elif raw_sources not in (None, []):
        invalid_source_seen = True

    primary = _absolute_https_url(original_primary)
    recovered = invalid_source_seen
    if not primary and valid_sources:
        primary = valid_sources[0]
        recovered = True
    if primary:
        parsed = urlsplit(primary)
        domain = (parsed.hostname or "").lower().removeprefix("www.")
        if original_primary != primary or original_domain != domain:
            recovered = True
        if primary not in valid_sources:
            valid_sources.insert(0, primary)
        sanitized["source_url"] = primary
        sanitized["source_domain"] = domain
        sanitized["verified_sources"] = valid_sources
        if recovered or record.get("provenance_status") == "quarantined":
            sanitized["provenance_status"] = "recovered"
            sanitized["provenance_error"] = "legacy_provenance_invalid"
        elif record.get("provenance_status") == "recovered":
            sanitized["provenance_status"] = "recovered"
        else:
            sanitized.pop("provenance_status", None)
            sanitized.pop("provenance_error", None)
        return sanitized

    sanitized["source_url"] = ""
    sanitized["source_domain"] = ""
    sanitized["verified_sources"] = []
    sanitized["provenance_status"] = "quarantined"
    sanitized["provenance_error"] = (
        "legacy_provenance_invalid" if original_primary or invalid_source_seen
        else "legacy_provenance_missing"
    )
    return sanitized


def sanitize_event_ledger_document(document: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a release-safe ledger document and aggregate non-sensitive notes."""
    sanitized = dict(document)
    events = document.get("events")
    if not isinstance(events, dict):
        return sanitized, []
    clean_events: dict[str, Any] = {}
    recovered = quarantined = 0
    for key, value in events.items():
        if not isinstance(value, dict):
            clean_events[key] = value
            continue
        clean = sanitize_event_record_provenance(value)
        clean_events[key] = clean
        if clean != value:
            status = clean.get("provenance_status")
            recovered += status == "recovered"
            quarantined += status == "quarantined"
    sanitized["events"] = clean_events
    notes = []
    if recovered:
        notes.append(f"event-ledger: repaired_provenance_records={recovered}")
    if quarantined:
        notes.append(f"event-ledger: quarantined_provenance_records={quarantined}")
    return sanitized, notes


def _tokens(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        values = value
    else:
        values = re.split(r"[,，;；|｜/／\\\s]+", str(value))
    return sorted({str(item).strip().casefold() for item in values if str(item).strip()})


def fact_fingerprint(event: dict[str, Any]) -> dict[str, str]:
    """Return stable person/location/action fingerprints for an event."""
    title = " ".join(str(event.get(key) or "") for key in ("title", "summary", "brief_summary"))
    # These common anchors make cross-source syndicated headlines converge
    # even when providers do not expose structured entities.
    vocabulary = {
        "person": ("trump", "powell", "fed", "netanyahu", "putin", "zelensky", "台積電", "nvidia"),
        "location": ("iran", "israel", "ukraine", "russia", "hormuz", "taiwan", "japan", "china", "日本", "台灣"),
        "action": ("attack", "airstrike", "war", "ceasefire", "truce", "tariff", "sanction", "earthquake", "tsunami", "供應中斷", "停火", "關稅"),
    }
    fingerprints: dict[str, str] = {}
    for kind, fields in FACT_FIELDS.items():
        values: list[str] = []
        for field in fields:
            values.extend(_tokens(event.get(field)))
        if not values:
            lower = title.casefold()
            values = [term for term in vocabulary[kind] if term.casefold() in lower]
        fingerprints[kind] = hashlib.sha256("|".join(sorted(set(values))).encode("utf-8")).hexdigest()[:16] if values else ""
    return fingerprints


def _published_bucket(value: Any, minutes: int = 30) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "unknown"
    try:
        timestamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return str(int(timestamp.timestamp()) // (minutes * 60))
    except ValueError:
        return raw[:16]


def canonical_event_key(event: dict[str, Any] | None) -> str:
    """Build a stable event key from topic, source facts and time bucket."""
    if not event:
        return "none"
    if event.get("kind") == "market_signal":
        instrument = event.get("instrument") or {}
        time_bucket = ""
        if event.get("realert_interval_minutes") and instrument.get("quote_time"):
            time_bucket = str(instrument.get("quote_time"))[:13]
        material = "|".join((
            "market", str(instrument.get("ticker") or "market"),
            str(instrument.get("quote_date") or "unknown"),
            str(event.get("signal_state") or event.get("risk_level") or "observe"),
            time_bucket,
        ))
    else:
        source_key = str(event.get("source_key") or event.get("source") or "").strip().casefold()
        if source_key == "financialjuice":
            # FJ ingress IDs and article URLs are transport identities, not
            # event identities.  Reuse the canonical fact/content key so a
            # replay from another mailbox or URL converges in this same
            # EventLedger.
            canonical_fact_key = str(event.get("canonical_fact_key") or "").strip()
            if canonical_fact_key:
                return hashlib.sha256(
                    f"financialjuice-fact|{canonical_fact_key.casefold()}".encode()
                ).hexdigest()[:32]
            from src.financialjuice_notification import financialjuice_notification_key

            fact_key = financialjuice_notification_key(event)
            if fact_key:
                return hashlib.sha256(fact_key.encode("utf-8")).hexdigest()[:32]
        facts = fact_fingerprint(event)
        source_url = event_source_url(event)
        compound_cluster = str(event.get("compound_event_cluster_key") or "").strip()
        if compound_cluster:
            material = f"compound|{compound_cluster}"
            return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
        topic = str(event.get("topic_key") or event.get("source_key") or event.get("short_label") or event.get("event_type") or "official").casefold()
        # A source URL is a fallback identity only.  Topic + facts + release
        # bucket lets syndicated reports converge across different URLs.
        identity = "|".join((topic, facts["person"], facts["location"], facts["action"], _published_bucket(event.get("released_at") or event.get("published_at"), 120)))
        # Escalation is a state transition of the same event, not a new
        # identity.  Keeping it out of the key lets the ledger record an
        # upgrade without replaying the original event after a cache reset.
        material = identity if any(facts.values()) else f"{identity}|{source_url}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def notification_theme_key(event: dict[str, Any] | None) -> str:
    """Project an event into a stable investor-facing notification theme.

    This is deliberately a projection over the existing EventLedger identity;
    it is not a second persistence layer.  Providers may supply an explicit
    key, while common market/news facts receive deterministic, material
    specific keys so a new URL or headline does not create a new alert.
    """
    if not isinstance(event, dict):
        return "unknown"
    source_key = str(event.get("source_key") or event.get("source") or "").strip().casefold()
    if source_key == "financialjuice":
        cluster = str(event.get("event_cluster_key") or "").strip().casefold()
        if cluster:
            return f"financialjuice-cluster:{cluster}"
        from src.financialjuice_notification import financialjuice_notification_key

        fact_key = financialjuice_notification_key(event)
        return fact_key or "financialjuice-event"
    explicit = str(event.get("notification_theme_key") or "").strip().casefold()
    if explicit:
        return explicit
    raw_instrument = event.get("instrument")
    instrument = raw_instrument if isinstance(raw_instrument, dict) else {}
    ticker = str(instrument.get("ticker") or event.get("ticker") or "").strip().upper()
    if str(event.get("kind") or "").casefold() == "market_signal" or ticker:
        return f"{ticker or 'market'}-price-move"
    topic = str(event.get("topic_key") or event.get("source_key") or event.get("event_type") or "event").strip().casefold()
    text = " ".join(str(event.get(key) or "") for key in ("title", "summary", "brief_summary")).casefold()
    # Same-region earthquakes are one investor theme even when USGS
    # revises the place name (Shikotan vs Nemuro): coalesce instead of
    # re-alerting, unless material state upgrades (magnitude/tsunami/
    # alert level) in material_state_changed.
    hazard = str(event.get("hazard_type") or "").strip().casefold()
    if hazard == "earthquake" or source_key == "usgs" or "earthquake" in text or "地震" in text:
        region = str(event.get("region_key") or "").strip().casefold()
        if not region:
            if "taiwan" in text or "台灣" in text:
                region = "taiwan"
            elif any(word in text for word in ("japan", "nemuro", "hokkaido", "kuril", "shikotan", "russia", "日本", "千島")):
                region = "japan-kuril"
            elif "philippines" in text or "菲律賓" in text:
                region = "philippines"
            elif "korea" in text or "韓國" in text:
                region = "korea"
            else:
                region = "global"
        return f"earthquake-{region}"
    if any(term in topic or term in text for term in ("fomc", "fed", "central-bank", "interest", "rate", "利率", "聯準")):
        if any(term in topic or term in text for term in ("official", "decision", "statement", "fomc", "公布", "決議")):
            return "fed-official-decision"
        return "fed-rate-outlook"
    if any(term in topic or term in text for term in ("tariff", "trade", "關稅", "貿易")):
        if any(term in topic or term in text for term in ("semiconductor", "chip", "半導體", "晶片")):
            return "us-semiconductor-policy"
        return "trade-policy"
    if any(term in topic or term in text for term in ("conflict", "war", "iran", "israel", "地緣", "衝突")):
        return "middle-east-conflict" if any(term in text for term in ("iran", "israel", "中東", "伊朗", "以色列")) else "geopolitical-conflict"
    anchors = [
        *(_tokens(event.get("person"))[:2]),
        *(_tokens(event.get("location"))[:2]),
        *(_tokens(event.get("action"))[:2]),
    ]
    suffix = "-".join(anchors) or hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
    return f"{topic or 'event'}-{suffix}"


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _material_state(event: dict[str, Any] | None) -> dict[str, Any]:
    """Return only fields that can justify a same-theme re-alert."""
    if not isinstance(event, dict):
        return {}
    raw_instrument = event.get("instrument")
    instrument = raw_instrument if isinstance(raw_instrument, dict) else {}
    percent = instrument.get("change_percent", event.get("change_percent"))
    try:
        numeric_percent = float(percent) if percent is not None else None
    except (TypeError, ValueError):
        numeric_percent = None
    direction = "up" if numeric_percent is not None and numeric_percent > 0 else "down" if numeric_percent is not None and numeric_percent < 0 else str(event.get("direction") or event.get("market_direction") or "").casefold()
    raw_impact = event.get("impact_confirmation")
    impact = raw_impact if isinstance(raw_impact, dict) else {}
    official = bool(event.get("official_confirmation") or event.get("official_confirmed") or event.get("crosscheck_status") in {"official_confirmed", "confirmed"})
    market = bool(event.get("market_sync_confirmed") or event.get("market_confirmation") or impact.get("confirmed"))
    risk = str(event.get("prstk_risk_level") or event.get("risk_level") or (event.get("prstk_risk") or {}).get("prstk_risk_level") or "R0").upper()
    return {
        "risk_rank": _risk_rank(risk),
        "risk": risk,
        "official_confirmation": official,
        "market_confirmation": market,
        "material_fact_version": str(event.get("material_fact_version") or event.get("fact_version") or "").strip(),
        "direction": direction,
        "price_bucket": (4 if numeric_percent is not None and abs(numeric_percent) >= 4 else 3 if numeric_percent is not None and abs(numeric_percent) >= 3 else 2 if numeric_percent is not None and abs(numeric_percent) > 1.5 else 0),
        "systemic_emergency": bool(event.get("systemic_emergency") or (risk == "R4" and official and market)),
        "magnitude": _float_or_none(event.get("magnitude")),
        "tsunami": bool(event.get("tsunami")),
        "hazard_alert_rank": {"green": 1, "yellow": 2, "orange": 3, "red": 4}.get(
            str(event.get("alert_level") or "").strip().casefold(), 0
        ),
    }


def material_state_changed(previous: dict[str, Any] | None, event: dict[str, Any] | None) -> bool:
    """Return whether an event contains a contract-approved material change."""
    current = _material_state(event)
    if not previous:
        return True
    if current.get("systemic_emergency") and not previous.get("systemic_emergency"):
        return True
    if current.get("official_confirmation") and not previous.get("official_confirmation"):
        return True
    if current.get("market_confirmation") and not previous.get("market_confirmation"):
        return True
    if int(current.get("risk_rank", 0)) > int(previous.get("risk_rank", 0)):
        return True
    if current.get("material_fact_version") and current.get("material_fact_version") != previous.get("material_fact_version"):
        return True
    if current.get("direction") and previous.get("direction") and current.get("direction") != previous.get("direction"):
        return True
    if int(current.get("price_bucket", 0)) > int(previous.get("price_bucket", 0)):
        return True
    # Hazard re-alert only on a real upgrade: magnitude +0.5, a new
    # tsunami flag, or a higher USGS alert level. A revised place name
    # at the same magnitude is the same event, not an update.
    current_mag = current.get("magnitude")
    previous_mag = previous.get("magnitude")
    if isinstance(current_mag, (int, float)) and isinstance(previous_mag, (int, float)):
        if float(current_mag) >= float(previous_mag) + 0.5:
            return True
    elif isinstance(current_mag, (int, float)) and previous_mag is None and previous.get("hazard_alert_rank") is not None:
        pass
    if current.get("tsunami") and not previous.get("tsunami"):
        return True
    previous_rank = int(previous.get("hazard_alert_rank", 0) or 0)
    if previous_rank > 0 and int(current.get("hazard_alert_rank", 0)) > previous_rank:
        return True
    return False


def taiwan_investor_priority(event: dict[str, Any] | None, *, now: datetime | None = None) -> int:
    """Return the Taiwan-session queue priority (1 is highest)."""
    current = now or datetime.now(UTC)
    try:
        from zoneinfo import ZoneInfo
        local = current.astimezone(ZoneInfo("Asia/Taipei"))
    except Exception:
        local = current
    minute = local.hour * 60 + local.minute
    in_session = local.weekday() < 5 and 8 * 60 + 45 <= minute <= 13 * 60 + 30
    if not in_session or not isinstance(event, dict):
        return 4
    raw_instrument = event.get("instrument")
    instrument = raw_instrument if isinstance(raw_instrument, dict) else {}
    ticker = str(instrument.get("ticker") or event.get("ticker") or "").upper()
    market = str(event.get("market") or event.get("region") or "").casefold()
    text = " ".join(str(event.get(key) or "") for key in ("topic_key", "event_type", "short_label", "title", "summary")).casefold()
    risk = str(event.get("prstk_risk_level") or event.get("risk_level") or (event.get("prstk_risk") or {}).get("prstk_risk_level") or "").upper()
    official = bool(event.get("official_confirmation") or event.get("official_confirmed") or event.get("crosscheck_status") in {"official_confirmed", "confirmed"})
    synced = bool(event.get("market_sync_confirmed") or event.get("market_confirmation") or (event.get("impact_confirmation") or {}).get("confirmed"))
    if risk == "R4" and official and synced:
        return 0
    if ticker in {"2330", "006208", "00685L", "TAIEX", "TPEX"} or market in {"taiwan", "tw", "台股", "台灣"} or any(term in text for term in ("台灣政策", "台股政策", "taiwan policy")):
        return 1
    if ticker in {"TSM", "NVDA", "SOX", "NASDAQ"} or any(term in text for term in ("semiconductor", "chip", "半導體", "晶片", "ai supply")):
        return 2
    if official or any(term in text for term in ("fed", "fomc", "cpi", "pce", "nfp", "usd/twd", "貨幣", "利率")):
        return 3
    return 4


def is_secondary_commentary(event: dict[str, Any] | None) -> bool:
    """Identify opinion-only discovery content without blocking evidence."""
    if not isinstance(event, dict):
        return False
    source_role = str(event.get("source_role") or "").casefold()
    source_tier = str(event.get("source_tier") or "").casefold()
    provider = str(event.get("provider") or event.get("source_key") or event.get("source") or "").casefold()
    commentary = bool(event.get("commentary_only") or event.get("is_commentary"))
    opinion = any(term in source_role or term in provider for term in ("commentary", "analyst", "broker", "yahoo", "google"))
    discovery = source_tier in {"discovery", "secondary", "public"} or opinion
    official = bool(event.get("official_confirmation") or event.get("official_confirmed") or event.get("crosscheck_status") in {"official_confirmed", "confirmed"})
    market_sync = bool(event.get("market_sync_confirmed") or event.get("market_confirmation") or (event.get("impact_confirmation") or {}).get("confirmed"))
    watchlist = bool(event.get("watchlist_trigger") or event.get("kind") == "market_signal")
    fj = event.get("vendor_importance")
    try:
        fj_priority = float(str(fj)) >= VENDOR_PRIORITY_THRESHOLD
    except (TypeError, ValueError):
        fj_priority = False
    return bool(commentary or (discovery and not official and not market_sync and not watchlist and not fj_priority))


class EventLedger:
    """Atomic JSON ledger with retention and concurrent-writer protection."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        retention_days: int = 30,
        lock_timeout_seconds: float = 30.0,
        lock_stale_after_seconds: float = 120.0,
    ) -> None:
        path_value = path or os.getenv("EVENT_LEDGER_PATH") or "site/data/event-ledger.json"
        self.path = Path(path_value)
        self.retention_days = max(30, int(retention_days))
        self.lock_timeout_seconds = max(0.1, float(lock_timeout_seconds))
        self.lock_stale_after_seconds = max(1.0, float(lock_stale_after_seconds))
        self.records: dict[str, dict[str, Any]] = {}
        self.delivery_claims: dict[str, dict[str, Any]] = {}
        self.load_error: str = ""
        self.load()

    def load(self) -> None:
        self.load_error = ""
        if not self.path.exists():
            self.records = {}
            self.delivery_claims = {}
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise TypeError("ledger envelope must be an object")
            rows = payload.get("events", payload) if isinstance(payload, dict) else {}
            if isinstance(rows, dict):
                self.records = {
                    str(key): sanitize_event_record_provenance(dict(value))
                    for key, value in rows.items() if isinstance(value, dict)
                }
            claims = payload.get("delivery_claims", {}) if isinstance(payload, dict) else {}
            if isinstance(claims, dict):
                self.delivery_claims = {
                    str(key): dict(value) for key, value in claims.items()
                    if isinstance(value, dict)
                }
        except (OSError, json.JSONDecodeError, TypeError):
            self.load_error = "ledger_unreadable"
            self.records = {}
            self.delivery_claims = {}

    def prune(self, now: datetime | None = None) -> int:
        current = now or datetime.now(UTC)
        cutoff = current - timedelta(days=self.retention_days)
        removed = 0
        for key, record in list(self.records.items()):
            history = record.get("delivery_history")
            if isinstance(history, list):
                record["delivery_history"] = [
                    item for item in history
                    if isinstance(item, dict) and self._timestamp(item.get("sent_at")) >= cutoff
                ]
            raw = record.get("last_reminded_at") or record.get("first_discovered_at")
            try:
                timestamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=UTC)
            except ValueError:
                timestamp = datetime.min.replace(tzinfo=UTC)
            if timestamp < cutoff:
                del self.records[key]
                removed += 1
        return removed

    def observe(self, event: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
        provenance = preflight_event_provenance(event)
        current = now or datetime.now(UTC)
        now_iso = current.isoformat()
        key = canonical_event_key(event)
        theme_key = notification_theme_key(event)
        state = _material_state(event)
        facts = fact_fingerprint(event)
        source_url = str(provenance.get("source_url") or "")
        if not source_url:
            source_url = _absolute_https_url(event_source_url(event))
        if not source_url:
            source_key = str(event.get("source_key") or event.get("source") or "").strip().casefold()
            if source_key == "financialjuice":
                from src.financialjuice_contract import FINANCIALJUICE_SOURCE_URL

                source_url = _absolute_https_url(FINANCIALJUICE_SOURCE_URL)
        if not source_url:
            sources = event.get("verified_sources") or event.get("sources") or event.get("evidence") or []
            if isinstance(sources, list):
                for source in sources:
                    raw_source = source.get("url") if isinstance(source, dict) else source
                    raw_text = str(raw_source or "").strip()
                    if not raw_text or ("://" not in raw_text and "." not in raw_text.split("/", 1)[0]):
                        continue
                    safe_source = _absolute_https_url(normalize_source_url(raw_source))
                    if safe_source:
                        source_url = safe_source
                        break
        source_domain = (urlsplit(source_url).hostname or "").lower().removeprefix("www.") if source_url else ""
        record = self.records.get(key)
        changed = False
        if record is None:
            risk_level = str(event.get("risk_level") or "觀察")
            record = {
                "canonical_key": key,
                "notification_theme_key": theme_key,
                "material_state": state,
                "event_type": event.get("event_type") or event.get("kind") or "market",
                "source_url": source_url,
                "source_domain": source_domain,
                "person_fingerprint": facts["person"],
                "location_fingerprint": facts["location"],
                "action_fingerprint": facts["action"],
                "first_discovered_at": now_iso,
                "last_reminded_at": None,
                "escalated": bool(event.get("escalation") or event.get("risk_level") == "高風險"),
                "risk_level": risk_level,
                "risk_rank": _risk_rank(risk_level),
                "verified_sources": [source_url] if source_url else [],
                "last_title": str(event.get("title") or event.get("summary") or ""),
                "compound_item_id": str(event.get("compound_item_id") or "") or None,
                "compound_event_cluster_key": str(event.get("compound_event_cluster_key") or "") or None,
                "last_decision": None,
                "decision_history": [],
                "updated_at": now_iso,
            }
            if not source_url:
                record["provenance_status"] = "quarantined"
                record["provenance_error"] = str(
                    provenance.get("reason") or "ledger_source_url_missing"
                )
            elif not provenance.get("ok"):
                record["provenance_status"] = "recovered"
                record["provenance_error"] = str(
                    provenance.get("reason") or "legacy_provenance_invalid"
                )
            self.records[key] = record
            is_new = True
            changed = True
        else:
            is_new = False
            previous_escalated = bool(record.get("escalated"))
            previous_rank = int(record.get("risk_rank", _risk_rank(record.get("risk_level"))))
            incoming_level = str(event.get("risk_level") or record.get("risk_level") or "觀察")
            incoming_rank = _risk_rank(incoming_level)
            risk_upgraded = incoming_rank > previous_rank
            if incoming_rank != previous_rank or incoming_level != record.get("risk_level"):
                record["risk_level"] = incoming_level
                record["risk_rank"] = incoming_rank
                changed = True
            for field in ("person", "location", "action"):
                if facts[field]:
                    field_name = f"{field}_fingerprint"
                    if record.get(field_name) != facts[field]:
                        record[field_name] = facts[field]
                        changed = True
            if source_url and source_url not in record.get("verified_sources", []):
                record.setdefault("verified_sources", []).append(source_url)
                changed = True
            if source_url and not record.get("source_url"):
                record["source_url"] = source_url
                record["source_domain"] = source_domain
                record["provenance_status"] = "verified"
                record.pop("provenance_error", None)
                changed = True
            if record.get("notification_theme_key") != theme_key:
                record["notification_theme_key"] = theme_key
                changed = True
            previous_state = record.get("material_state") if isinstance(record.get("material_state"), dict) else {}
            if material_state_changed(previous_state, event):
                record["material_state"] = state
                changed = True
            escalated = bool(record.get("escalated") or event.get("escalation") or incoming_rank >= 2)
            if escalated != bool(record.get("escalated")):
                record["escalated"] = escalated
                changed = True
        sources = event.get("verified_sources") or event.get("sources") or event.get("evidence") or []
        for source in sources if isinstance(sources, list) else []:
            raw_source = source.get("url") if isinstance(source, dict) else source
            raw_text = str(raw_source or "").strip()
            if raw_text and "://" not in raw_text and "." not in raw_text.split("/", 1)[0]:
                continue
            url = _absolute_https_url(normalize_source_url(raw_source))
            if url and url not in record.setdefault("verified_sources", []):
                record["verified_sources"].append(url)
                changed = True
        if changed:
            record["updated_at"] = now_iso
        removed = self.prune(current)
        # Keep upgrade detection in the return value only; it is a delivery
        # decision, not durable event content.
        if record.get("risk_rank", 0) >= 0 and is_new:
            risk_upgraded = False
        else:
            risk_upgraded = locals().get("risk_upgraded", False)
        escalation_upgraded = bool(
            not is_new and event.get("escalation") and not locals().get("previous_escalated", False)
        )
        return {**record, "is_new": is_new, "risk_upgraded": risk_upgraded,
                "escalation_upgraded": escalation_upgraded, "changed": bool(changed or removed)}

    def theme_decision(
        self,
        event: dict[str, Any],
        *,
        now: datetime | None = None,
        window_seconds: int = THEME_WINDOW_SECONDS,
    ) -> dict[str, Any]:
        """Decide whether a candidate is a new investor-theme notification.

        Every outcome is returned with an explicit reason.  Suppressed rows
        remain in the same EventLedger and can therefore update the Mini App
        evidence without sending another Telegram message.
        """
        current = now or datetime.now(UTC)
        theme = notification_theme_key(event)
        state = _material_state(event)
        candidates = [
            record for record in self.records.values()
            if isinstance(record, dict)
            and record.get("notification_theme_key") == theme
            and (record.get("last_theme_notification_at") or record.get("last_reminded_at"))
        ]
        latest: dict[str, Any] | None = None
        latest_time = datetime.min.replace(tzinfo=UTC)
        for record in candidates:
            raw = record.get("last_theme_notification_at") or record.get("last_reminded_at")
            stamp = self._timestamp(raw)
            if stamp > latest_time:
                latest, latest_time = record, stamp
        within_window = latest is not None and (current - latest_time).total_seconds() < max(0, int(window_seconds))
        changed = material_state_changed((latest or {}).get("material_state") if latest else None, event)
        if latest is not None and not changed:
            # The two-hour window is a coalescing window, not a re-arm timer.
            # An unchanged theme stays suppressed overnight and across later
            # releases until a contract-approved material state changes.
            reason = "same_theme_within_2h" if within_window else "same_theme_unchanged"
            status = "suppressed"
            allowed = False
        else:
            reason = "material_state_change" if latest else "new_theme"
            status = "eligible"
            allowed = True
        decision = {
            "allowed": allowed,
            "status": status,
            "reason": reason,
            "notification_theme_key": theme,
            "event_key": canonical_event_key(event),
            "risk": state.get("risk", "R0"),
            "theme_window": window_seconds,
            "material_state_changed": changed,
            "last_notified_at": latest_time.isoformat() if latest else None,
        }
        self.record_decision(event, decision, now=current)
        return decision

    def mark_theme_notified(self, event: dict[str, Any], *, now: datetime | None = None) -> None:
        """Record the last successful notification for a theme."""
        current = now or datetime.now(UTC)
        key = canonical_event_key(event)
        self.observe(event, now=current)
        record = self.records[key]
        record["notification_theme_key"] = notification_theme_key(event)
        record["material_state"] = _material_state(event)
        record["last_theme_notification_at"] = current.isoformat()
        record["last_notified_at"] = current.isoformat()
        record["updated_at"] = current.isoformat()

    def should_remind(self, event: dict[str, Any], *, cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS, now: datetime | None = None) -> bool:
        current = now or datetime.now(UTC)
        key = canonical_event_key(event)
        record = self.records.get(key)
        if record is None:
            return True
        # New-format delivery records are governed by material state, never by
        # elapsed time.  Keep the legacy cooldown only for old records that
        # have a reminder timestamp but no material delivery marker.
        if record.get("last_theme_notification_at") or record.get("last_notified_at"):
            return material_state_changed(record.get("material_state"), event)
        if material_state_changed(record.get("material_state"), event):
            return True
        raw = record.get("last_reminded_at")
        if not raw:
            return True
        try:
            reminded = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if reminded.tzinfo is None:
                reminded = reminded.replace(tzinfo=UTC)
            return current - reminded >= timedelta(seconds=cooldown_seconds)
        except ValueError:
            return True

    def mark_reminded(self, event: dict[str, Any], *, now: datetime | None = None) -> str:
        current = now or datetime.now(UTC)
        key = canonical_event_key(event)
        self.observe(event, now=current)
        self.records[key]["last_reminded_at"] = current.isoformat()
        self.records[key]["escalated"] = bool(self.records[key].get("escalated") or event.get("escalation") or event.get("risk_level") == "高風險")
        return key

    def delivery_history(self) -> list[dict[str, Any]]:
        """Return alert-budget rows from the durable ledger.

        Older ledgers only have ``last_reminded_at``.  They are represented as
        one legacy row so the cooldown remains fail-closed while new sends
        record every material delivery for hourly and per-event budgets.
        """
        rows: list[dict[str, Any]] = []
        for key, record in self.records.items():
            history = record.get("delivery_history")
            if isinstance(history, list) and history:
                for item in history:
                    if isinstance(item, dict) and item.get("sent_at"):
                        rows.append({**item, "event_key": str(item.get("event_key") or key)})
                continue
            reminded = record.get("last_reminded_at")
            if reminded:
                rows.append({
                    "event_key": key,
                    "sent_at": reminded,
                    "importance": record.get("risk_level", "normal"),
                    "legacy": True,
                })
        return rows

    @staticmethod
    def preflight_delivery(event: dict[str, Any] | None) -> dict[str, Any]:
        """Validate delivery provenance without claiming or recording delivery.

        The sender must never be the first component to discover that an
        event cannot be persisted.  This read-only check is intentionally
        smaller than ``observe``: it does not mutate the ledger, consume an
        idempotency claim, or create a delivery row.
        """
        return preflight_event_provenance(event)

    def record_decision(
        self,
        event: dict[str, Any],
        decision: dict[str, Any] | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist a notification decision and its explicit blocking reason."""
        current = now or datetime.now(UTC)
        key = canonical_event_key(event)
        self.observe(event, now=current)
        record = self.records[key]
        raw = decision if isinstance(decision, dict) else {}
        nested: dict[str, Any] = {}
        if isinstance(event.get("notification"), dict):
            nested = event["notification"]
        reasons = raw.get("reasons") or raw.get("pending_reasons") or event.get("pending_reasons") or []
        if not isinstance(reasons, (list, tuple)):
            reasons = [str(reasons)] if reasons else []
        row: dict[str, Any] = {
            "recorded_at": current.isoformat(),
            "allowed": bool(raw.get("allowed", nested.get("allowed", False))),
            "status": str(raw.get("status") or nested.get("status") or "pending"),
            "reason": str(raw.get("reason") or (reasons[0] if reasons else "")),
            "reasons": [str(item) for item in reasons if str(item).strip()],
            "notification_theme_key": notification_theme_key(event),
            "event_key": key,
            "risk": _material_state(event).get("risk", "R0"),
            "theme_window": raw.get("theme_window", THEME_WINDOW_SECONDS),
            "material_state_changed": bool(raw.get("material_state_changed", False)),
            "last_notified_at": raw.get("last_notified_at"),
            "taiwan_priority": taiwan_investor_priority(event, now=current),
        }
        record["last_decision"] = row
        history = record.setdefault("decision_history", [])
        if not isinstance(history, list):
            history = []
            record["decision_history"] = history
        history.append(row)
        record["decision_history"] = history[-20:]
        record["updated_at"] = current.isoformat()
        return row

    def record_delivery(
        self,
        event: dict[str, Any],
        *,
        sent_at: datetime | None = None,
        trace_id: str | None = None,
        reason: str = "delivered",
    ) -> dict[str, Any]:
        """Append a bounded, provenance-safe delivery row to the event record."""
        current = sent_at or datetime.now(UTC)
        key = canonical_event_key(event)
        self.observe(event, now=current)
        record = self.records[key]
        history = record.setdefault("delivery_history", [])
        if not isinstance(history, list):
            history = []
            record["delivery_history"] = history
        trace = str(trace_id or event.get("trace_id") or "").strip()
        if trace and any(str(item.get("trace_id") or "") == trace for item in history if isinstance(item, dict)):
            return history[-1] if history else {}
        row: dict[str, Any] = {
            "event_key": key,
            "notification_id": str(event.get("notification_id") or event.get("compound_item_id") or key),
            "sent_at": current.isoformat(),
            "importance": str(event.get("importance") or event.get("risk_level") or "normal"),
            "alert_type": str(event.get("alert_type") or event.get("event_type") or event.get("kind") or "market"),
            "lifecycle_state": str(event.get("lifecycle_state") or "confirmed"),
            "reason": reason,
            "notification_theme_key": notification_theme_key(event),
            "risk": _material_state(event).get("risk", "R0"),
            "taiwan_priority": taiwan_investor_priority(event, now=current),
            "material_state_changed": True,
        }
        # Preserve release-bound provenance needed to reconcile a FinancialJuice
        # observation from ingress through delivery. Legacy events simply omit
        # these optional fields.
        for field in (
            "release_id", "snapshot_id", "delivery_status", "observation_id_hash",
            "item_id", "event_cluster_key", "vendor_importance", "prstk_risk",
            "notification_reason", "parser_version", "received_at", "notification_key",
            "delivery_receipts", "ingested_at", "candidate_at", "writer_wait_ms",
            "release_ready_at", "telegram_attempted_at", "delivery_result", "delay_reason",
            "source_url", "source_domain", "workflow_run_id", "alert_lane", "anchor_key",
            "market_scope", "decision_fingerprint", "event_policy_reason",
        ):
            value = event.get(field)
            if value not in (None, "", [], {}):
                row[field] = value
        if trace:
            row["trace_id"] = trace
        history.append(row)
        # Retain enough rows for the hourly/per-event limits without allowing a
        # malformed producer to grow the public ledger indefinitely.
        record["delivery_history"] = history[-100:]
        record["last_reminded_at"] = current.isoformat()
        record["last_theme_notification_at"] = current.isoformat()
        record["last_notified_at"] = current.isoformat()
        record["notification_theme_key"] = notification_theme_key(event)
        record["material_state"] = _material_state(event)
        record["updated_at"] = current.isoformat()
        return row

    @staticmethod
    def _timestamp(value: Any) -> datetime:
        try:
            timestamp = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
            return timestamp.replace(tzinfo=timestamp.tzinfo or UTC)
        except (TypeError, ValueError):
            return datetime.min.replace(tzinfo=UTC)

    @classmethod
    def _merge_record(cls, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
        """Merge two writer views without dropping newer evidence or reminders."""
        left = sanitize_event_record_provenance(left)
        right = sanitize_event_record_provenance(right)
        left_time = cls._timestamp(left.get("updated_at") or left.get("last_reminded_at"))
        right_time = cls._timestamp(right.get("updated_at") or right.get("last_reminded_at"))
        newest, older = (right, left) if right_time >= left_time else (left, right)
        merged = dict(older)
        merged.update(newest)

        first_values = [cls._timestamp(item.get("first_discovered_at")) for item in (left, right)]
        first = min(first_values)
        if first != datetime.min.replace(tzinfo=UTC):
            merged["first_discovered_at"] = first.isoformat()
        reminder_values = [cls._timestamp(item.get("last_reminded_at")) for item in (left, right)]
        reminder = max(reminder_values)
        if reminder != datetime.min.replace(tzinfo=UTC):
            merged["last_reminded_at"] = reminder.isoformat()
        merged["escalated"] = bool(left.get("escalated") or right.get("escalated"))
        merged["risk_rank"] = max(int(left.get("risk_rank", 0) or 0), int(right.get("risk_rank", 0) or 0))
        if left.get("notification_theme_key") or right.get("notification_theme_key"):
            merged["notification_theme_key"] = str(right.get("notification_theme_key") or left.get("notification_theme_key"))
        theme_times = [cls._timestamp(item.get("last_theme_notification_at")) for item in (left, right)]
        theme_time = max(theme_times)
        if theme_time != datetime.min.replace(tzinfo=UTC):
            merged["last_theme_notification_at"] = theme_time.isoformat()
            merged["last_notified_at"] = theme_time.isoformat()
        merged["material_state"] = right.get("material_state") or left.get("material_state") or {}
        verified = list(dict.fromkeys([
            *(left.get("verified_sources") or []),
            *(right.get("verified_sources") or []),
        ]))
        if verified:
            merged["verified_sources"] = verified
        deliveries = [
            *(left.get("delivery_history") or []),
            *(right.get("delivery_history") or []),
        ]
        unique: dict[str, dict[str, Any]] = {}
        for item in deliveries:
            if not isinstance(item, dict):
                continue
            identity = str(item.get("trace_id") or f"{item.get('sent_at', '')}:{item.get('reason', '')}")
            unique[identity] = item
        if unique:
            merged["delivery_history"] = sorted(
                unique.values(), key=lambda item: cls._timestamp(item.get("sent_at"))
            )[-100:]
        return sanitize_event_record_provenance(merged)

    @staticmethod
    def _read_payload(path: Path) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (OSError, json.JSONDecodeError, TypeError):
            return {}

    @staticmethod
    def _path_is_readable(path: Path) -> bool:
        """Treat an existing malformed ledger as unsafe, never as empty."""
        if not path.exists():
            return True
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return False
        return isinstance(payload, dict)

    @staticmethod
    def _payload_metadata(payload: dict[str, Any]) -> dict[str, Any]:
        """Keep envelope metadata without duplicating legacy event rows."""
        if "events" not in payload:
            return {}
        return {
            key: value for key, value in payload.items()
            if key not in {"events", "delivery_claims"}
        }

    @classmethod
    def _read_records(cls, path: Path) -> dict[str, dict[str, Any]]:
        payload = cls._read_payload(path)
        rows = payload.get("events", payload)
        if isinstance(rows, dict):
            return {
                str(key): sanitize_event_record_provenance(dict(value))
                for key, value in rows.items() if isinstance(value, dict)
            }
        return {}

    @classmethod
    def _read_claims(cls, path: Path) -> dict[str, dict[str, Any]]:
        payload = cls._read_payload(path)
        claims = payload.get("delivery_claims", {})
        if isinstance(claims, dict):
            return {str(key): dict(value) for key, value in claims.items() if isinstance(value, dict)}
        return {}

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        """Acquire a portable sidecar lock for the read/merge/replace cycle."""
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        deadline = time.monotonic() + self.lock_timeout_seconds
        while True:
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(f"pid={os.getpid()}\n")
                break
            except FileExistsError:
                try:
                    if time.time() - lock_path.stat().st_mtime > self.lock_stale_after_seconds:
                        lock_path.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for event ledger lock: {lock_path}") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass

    def save(self) -> None:
        with self._write_lock():
            # Reload while holding the lock: another process may have saved
            # after this instance was created.  Merge prevents lost events.
            payload = self._read_payload(self.path)
            merged = self._read_records(self.path)
            for key, record in self.records.items():
                merged[key] = self._merge_record(merged[key], record) if key in merged else dict(record)
            current_claims = self._read_claims(self.path)
            merged_claims = dict(current_claims)
            for key, claim in self.delivery_claims.items():
                if key in merged_claims:
                    merged_claims[key] = self._merge_claim(merged_claims[key], claim)
                else:
                    merged_claims[key] = dict(claim)
            self.records = merged
            self.delivery_claims = merged_claims
            self._write_payload_locked(
                {
                    **self._payload_metadata(payload),
                    "schema_version": 1,
                    "retention_days": self.retention_days,
                    "events": self.records,
                    "delivery_claims": self.delivery_claims,
                }
            )

    @classmethod
    def _merge_claim(cls, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
        """Merge redacted claim state without allowing stale writers to regress it."""
        left_time = cls._timestamp(left.get("updated_at") or left.get("claimed_at"))
        right_time = cls._timestamp(right.get("updated_at") or right.get("claimed_at"))
        newest = dict(right if right_time >= left_time else left)
        delivered = sorted(set(
            str(item) for item in [
                *(left.get("delivered_recipient_hashes") or []),
                *(right.get("delivered_recipient_hashes") or []),
            ] if str(item)
        ))
        if delivered:
            newest["delivered_recipient_hashes"] = delivered
        return newest

    def _write_payload_locked(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.path)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _delivery_hashes(records: dict[str, dict[str, Any]], notification_key: str) -> set[str]:
        delivered: set[str] = set()
        for record in records.values():
            for row in record.get("delivery_history") or []:
                if not isinstance(row, dict) or str(row.get("notification_key") or "") != notification_key:
                    continue
                receipts = row.get("delivery_receipts")
                if isinstance(receipts, list):
                    for receipt in receipts:
                        if isinstance(receipt, dict) and str(receipt.get("delivery_status") or receipt.get("status") or "") == "delivered":
                            value = receipt.get("recipient_hash") or receipt.get("chat_id_hash")
                            if value:
                                delivered.add(str(value))
                elif str(row.get("delivery_status") or row.get("status") or "") == "delivered":
                    value = row.get("recipient_hash") or row.get("chat_id_hash")
                    if value:
                        delivered.add(str(value))
        return delivered

    def claim_notification(
        self,
        notification_key: str,
        *,
        slot_key: str = "",
        recipient_hashes: tuple[str, ...] = (),
        aliases: tuple[str, ...] = (),
        now: datetime | None = None,
        run_id: str = "",
        lease_seconds: int = DELIVERY_CLAIM_LEASE_SECONDS,
    ) -> dict[str, Any]:
        """Atomically reserve one notification across all producer workflows."""
        key = str(notification_key or "").strip()
        if not key:
            return {"status": "blocked", "reason": "notification_key_missing", "pending_recipient_hashes": []}
        current = now or datetime.now(UTC)
        now_iso = current.isoformat()
        recipients = tuple(dict.fromkeys(str(item) for item in recipient_hashes if str(item)))
        with self._write_lock():
            payload = self._read_payload(self.path)
            records = self._read_records(self.path)
            claims = self._read_claims(self.path)
            claim = dict(claims.get(key) or {})
            alias_keys = tuple(dict.fromkeys(str(item).strip() for item in aliases if str(item).strip() and str(item).strip() != key))
            alias_claims = [dict(claims.get(alias) or {}) for alias in alias_keys]
            delivered = self._delivery_hashes(records, key)
            delivered.update(str(item) for item in claim.get("delivered_recipient_hashes") or [] if str(item))
            for alias in alias_keys:
                delivered.update(self._delivery_hashes(records, alias))
            for alias_claim in alias_claims:
                delivered.update(str(item) for item in alias_claim.get("delivered_recipient_hashes") or [] if str(item))
            configured = tuple(dict.fromkeys(str(item) for item in (claim.get("recipient_hashes") or []) + list(recipients) if str(item)))
            pending = [item for item in configured if item not in delivered]
            if not configured:
                pending = list(recipients)
                configured = recipients
            lease_until = self._timestamp(claim.get("lease_until"))
            if not pending:
                claim.update({
                    "notification_key": key, "slot_key": slot_key or claim.get("slot_key") or "",
                    "status": "delivered", "recipient_hashes": list(configured),
                    "delivered_recipient_hashes": sorted(delivered), "updated_at": now_iso,
                })
                claims[key] = claim
                self._write_payload_locked({**self._payload_metadata(payload), "schema_version": 1, "events": records, "delivery_claims": claims})
                self.delivery_claims = claims
                self.records = records
                return {"status": "already_delivered", "notification_key": key, "pending_recipient_hashes": []}
            if any(str(item.get("status") or "") == "uncertain" for item in alias_claims):
                return {"status": "uncertain", "notification_key": key, "pending_recipient_hashes": pending}
            if any(
                str(item.get("status") or "") == "in_flight"
                and self._timestamp(item.get("lease_until")) > current
                for item in alias_claims
            ):
                return {"status": "in_flight", "notification_key": key, "pending_recipient_hashes": pending}
            if str(claim.get("status") or "") == "uncertain":
                return {"status": "uncertain", "notification_key": key, "pending_recipient_hashes": pending}
            if str(claim.get("status") or "") == "in_flight" and lease_until > current:
                return {"status": "in_flight", "notification_key": key, "pending_recipient_hashes": pending}
            claim = {
                "notification_key": key,
                "slot_key": slot_key or claim.get("slot_key") or "",
                "status": "in_flight",
                "recipient_hashes": list(configured),
                "delivered_recipient_hashes": sorted(delivered),
                "attempted_recipient_hashes": pending,
                "claimed_at": now_iso,
                "lease_until": (current + timedelta(seconds=max(1, int(lease_seconds)))).isoformat(),
                "run_id_hash": hashlib.sha256(str(run_id).encode("utf-8")).hexdigest()[:12] if run_id else "",
                "updated_at": now_iso,
            }
            claims[key] = claim
            self._write_payload_locked({**self._payload_metadata(payload), "schema_version": 1, "events": records, "delivery_claims": claims})
            self.delivery_claims = claims
            self.records = records
            return {"status": "claimed", "notification_key": key, "pending_recipient_hashes": pending}

    def claim_scheduled_brief(
        self,
        anchor_key: str,
        *,
        decision_fingerprint: str,
        market_scope: str = "",
        evidence_fingerprint: str = "",
        material_changes: tuple[str, ...] = (),
        delivery_policy: str = "material_event",
        recipient_hashes: tuple[str, ...] = (),
        now: datetime | None = None,
        run_id: str = "",
        lease_seconds: int = DELIVERY_CLAIM_LEASE_SECONDS,
    ) -> dict[str, Any]:
        """Atomically claim one scheduled anchor under the selected policy.

        Scheduled brief content is release-bound and may legitimately change
        when prices are hydrated.  The delivery identity must therefore be
        the anchor.  ``material_event`` keeps the historical coalescing policy
        for callers that use this API for event-like delivery; the production
        fixed-anchor lane uses ``scheduled_anchor`` and sends each eligible
        anchor once even when the decision is unchanged.  This method keeps
        that distinction inside the same file lock used by all delivery lanes.
        """
        anchor = str(anchor_key or "").strip()
        fingerprint = str(decision_fingerprint or "").strip()
        if not anchor:
            return {"status": "blocked", "reason": "anchor_key_missing", "pending_recipient_hashes": []}
        if not fingerprint:
            return {"status": "blocked", "reason": "decision_fingerprint_missing", "pending_recipient_hashes": []}
        policy = str(delivery_policy or "material_event").strip().casefold()
        if policy not in {"scheduled_anchor", "material_event"}:
            return {"status": "blocked", "reason": "delivery_policy_invalid", "pending_recipient_hashes": []}
        current = now or datetime.now(UTC)
        now_iso = current.isoformat()
        recipients = tuple(dict.fromkeys(str(item) for item in recipient_hashes if str(item)))
        claim_key = f"scheduled-anchor:{anchor}"
        market = self._scheduled_market_namespace(anchor, market_scope)
        with self._write_lock():
            if not self._path_is_readable(self.path):
                return {
                    "status": "suppressed",
                    "notification_key": claim_key,
                    "delivery_eligible": False,
                    "suppression_reason": "ledger_unreadable",
                    "pending_recipient_hashes": [],
                }
            payload = self._read_payload(self.path)
            records = self._read_records(self.path)
            claims = self._read_claims(self.path)
            claim = dict(claims.get(claim_key) or {})

            if str(claim.get("status") or "") == "delivered":
                delivered = {
                    str(item) for item in claim.get("delivered_recipient_hashes") or [] if str(item)
                }
                if set(recipients).issubset(delivered):
                    return {
                        "status": "already_delivered",
                        "notification_key": claim_key,
                        "pending_recipient_hashes": [],
                        "recipient_hashes": list(claim.get("recipient_hashes") or []),
                        "delivered_recipient_hashes": sorted(delivered),
                    }
            lease_until = self._timestamp(claim.get("lease_until"))
            if str(claim.get("status") or "") == "uncertain":
                return {"status": "uncertain", "notification_key": claim_key, "pending_recipient_hashes": []}
            if str(claim.get("status") or "") == "in_flight" and lease_until > current:
                return {"status": "in_flight", "notification_key": claim_key, "pending_recipient_hashes": []}

            # Legacy claims wrote the plain slot key.  Read them as aliases so
            # a migration cannot resend an already-delivered report.
            legacy_aliases = {anchor}
            anchor_parts = anchor.split(":", 2)
            if len(anchor_parts) == 3:
                legacy_aliases.add(f"{anchor_parts[1]}-{anchor_parts[2]}")
            legacy_claims = [
                item for item in claims.values()
                if isinstance(item, dict) and str(item.get("slot_key") or "") in legacy_aliases
            ]
            legacy_delivered_claims = [
                item for item in legacy_claims if str(item.get("status") or "") == "delivered"
            ]
            legacy_delivered = {
                str(recipient)
                for item in legacy_delivered_claims
                for recipient in item.get("delivered_recipient_hashes") or []
                if str(recipient)
            }
            legacy_configured = {
                str(recipient)
                for item in legacy_delivered_claims
                for recipient in item.get("recipient_hashes") or []
                if str(recipient)
            }
            if legacy_delivered_claims and set(recipients).issubset(legacy_delivered):
                return {
                    "status": "already_delivered",
                    "notification_key": claim_key,
                    "pending_recipient_hashes": [],
                    "recipient_hashes": sorted(legacy_configured),
                    "delivered_recipient_hashes": sorted(legacy_delivered),
                }
            if legacy_delivered:
                claim["recipient_hashes"] = sorted(
                    set(claim.get("recipient_hashes") or []) | legacy_configured | set(recipients)
                )
                claim["delivered_recipient_hashes"] = sorted(
                    set(claim.get("delivered_recipient_hashes") or []) | legacy_delivered
                )

            latest_key, latest = self._latest_scheduled_claim(claims, market, exclude=claim_key)
            if latest is not None:
                if policy != "scheduled_anchor" and str(latest.get("decision_fingerprint") or "") == fingerprint:
                    return {
                        "status": "same_decision",
                        "notification_key": claim_key,
                        "same_as": latest_key,
                        "comparison_notification_key": latest_key,
                        "material_changes": [],
                        "delivery_eligible": False,
                        "suppression_reason": "same_decision_unchanged",
                        "pending_recipient_hashes": [],
                    }
                if str(latest.get("status") or "") == "in_flight" and self._timestamp(latest.get("lease_until")) > current:
                    return {
                        "status": "in_flight",
                        "notification_key": claim_key,
                        "same_as": latest_key,
                        "comparison_notification_key": latest_key,
                        "material_changes": list(material_changes) or ["previous_delivery_in_flight"],
                        "delivery_eligible": False,
                        "suppression_reason": "previous_market_delivery_in_flight",
                        "pending_recipient_hashes": [],
                    }

            delivered = set(str(item) for item in claim.get("delivered_recipient_hashes") or [] if str(item))
            configured = tuple(
                dict.fromkeys(
                    str(item)
                    for item in (claim.get("recipient_hashes") or []) + list(recipients)
                    if str(item)
                )
            )
            pending = [item for item in configured if item not in delivered]
            if not configured:
                configured = recipients
                pending = list(recipients)
            claims[claim_key] = {
                "kind": "scheduled_brief",
                "notification_key": claim_key,
                "anchor_key": anchor,
                "slot_key": anchor,
                "market_scope": market,
                "decision_fingerprint": fingerprint,
                "evidence_fingerprint": str(evidence_fingerprint or "").strip(),
                "delivery_policy": policy,
                "material_changes": list(
                    dict.fromkeys(str(item) for item in material_changes if str(item).strip())
                ),
                "delivery_eligible": True,
                "suppression_reason": "",
                "status": "in_flight",
                "recipient_hashes": list(configured),
                "delivered_recipient_hashes": sorted(delivered),
                "attempted_recipient_hashes": pending,
                "claimed_at": now_iso,
                "lease_until": (current + timedelta(seconds=max(1, int(lease_seconds)))).isoformat(),
                "run_id_hash": hashlib.sha256(str(run_id).encode("utf-8")).hexdigest()[:12] if run_id else "",
                "updated_at": now_iso,
            }
            self._write_payload_locked({
                **self._payload_metadata(payload),
                "schema_version": 1,
                "events": records,
                "delivery_claims": claims,
            })
            self.delivery_claims = claims
            self.records = records
            return {
                "status": "claimed",
                "notification_key": claim_key,
                "comparison_notification_key": latest_key or "",
                "material_changes": (
                    list(dict.fromkeys(str(item) for item in material_changes if str(item).strip()))
                    or (
                        ["decision_fingerprint_changed"]
                        if latest is not None
                        else ["initial_market_decision"]
                    )
                ),
                "delivery_eligible": True,
                "suppression_reason": "",
                "pending_recipient_hashes": pending,
            }

    @staticmethod
    def _scheduled_market_namespace(anchor: str, market_scope: str = "") -> str:
        """Normalize a report market so cross-day comparisons stay scoped."""
        scope = str(market_scope or "").strip().casefold()
        if scope in {"us", "美股", "us_equity"} or str(anchor).startswith("us:"):
            return "us"
        if scope in {"taiwan", "台股", "taiwan_equity"} or str(anchor).startswith("taiwan:"):
            return "taiwan"
        return scope or "unknown"

    @classmethod
    def _latest_scheduled_claim(
        cls,
        claims: dict[str, dict[str, Any]],
        market: str,
        *,
        exclude: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        """Return only the most recent delivered/in-flight brief for a market.

        Comparing every historical fingerprint permanently would make a
        legitimate A→B→A recovery impossible.  The immediately preceding
        market decision is the comparison baseline; older history remains
        available for audit and legacy alias checks.
        """
        candidates: list[tuple[datetime, str, dict[str, Any]]] = []
        for key, row in claims.items():
            if key == exclude or not isinstance(row, dict):
                continue
            if str(row.get("kind") or "") != "scheduled_brief":
                continue
            row_market = cls._scheduled_market_namespace(
                str(row.get("anchor_key") or row.get("slot_key") or key),
                str(row.get("market_scope") or ""),
            )
            if row_market != market:
                continue
            status = str(row.get("status") or "")
            if status not in {"delivered", "in_flight"}:
                continue
            timestamp = cls._timestamp(row.get("delivered_at") or row.get("updated_at") or row.get("claimed_at"))
            candidates.append((timestamp, key, row))
        if not candidates:
            return "", None
        _timestamp_value, key, row = max(candidates, key=lambda item: (item[0], item[1]))
        return key, row

    def scheduled_decision_preview(
        self,
        anchor_key: str,
        *,
        decision_fingerprint: str,
        market_scope: str = "",
        delivery_policy: str = "material_event",
    ) -> dict[str, Any]:
        """Read the scheduled delivery comparison without claiming it."""
        anchor = str(anchor_key or "").strip()
        fingerprint = str(decision_fingerprint or "").strip()
        if not anchor or not fingerprint:
            return {"delivery_eligible": False, "suppression_reason": "comparison_identity_missing"}
        policy = str(delivery_policy or "material_event").strip().casefold()
        if policy not in {"scheduled_anchor", "material_event"}:
            return {"delivery_eligible": False, "suppression_reason": "delivery_policy_invalid"}
        if not self._path_is_readable(self.path):
            return {
                "delivery_eligible": False,
                "comparison_notification_key": "",
                "material_changes": [],
                "suppression_reason": "ledger_unreadable",
            }
        claims = self._read_claims(self.path)
        claim_key = f"scheduled-anchor:{anchor}"
        own = claims.get(claim_key) or {}
        if str(own.get("status") or "") == "delivered":
            return {
                "delivery_eligible": False,
                "comparison_notification_key": claim_key,
                "material_changes": [],
                "suppression_reason": "anchor_already_delivered",
            }
        market = self._scheduled_market_namespace(anchor, market_scope)
        latest_key, latest = self._latest_scheduled_claim(claims, market, exclude=claim_key)
        if policy != "scheduled_anchor" and latest is not None and str(latest.get("decision_fingerprint") or "") == fingerprint:
            return {
                "delivery_eligible": False,
                "comparison_notification_key": latest_key,
                "material_changes": [],
                "suppression_reason": "same_decision_unchanged",
            }
        return {
            "delivery_eligible": True,
            "comparison_notification_key": latest_key,
            "material_changes": ["initial_market_decision"] if latest is None else ["decision_fingerprint_changed"],
            "suppression_reason": "",
        }

    def complete_notification_claim(
        self,
        notification_key: str,
        *,
        delivered_recipient_hashes: tuple[str, ...] = (),
        failed_recipient_hashes: tuple[str, ...] = (),
        uncertain: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically close a claim and preserve recipient-level retry state."""
        key = str(notification_key or "").strip()
        current = now or datetime.now(UTC)
        with self._write_lock():
            payload = self._read_payload(self.path)
            records = self._read_records(self.path)
            claims = self._read_claims(self.path)
            claim = dict(claims.get(key) or {})
            delivered = set(str(item) for item in claim.get("delivered_recipient_hashes") or [] if str(item))
            delivered.update(str(item) for item in delivered_recipient_hashes if str(item))
            # A manual explicit resend completes a claim that was never
            # claimed first (key ``<key>:manual:<run>``), so the stored
            # claim has no recipient_hashes. Record the attempted set
            # (delivered + failed) as the configured recipients; otherwise
            # callers see an empty configured set and misclassify a fully
            # delivered resend as sent_partial.
            configured = set(str(item) for item in claim.get("recipient_hashes") or [] if str(item))
            configured.update(delivered)
            configured.update(
                str(item) for item in failed_recipient_hashes if str(item)
            )
            pending = configured - delivered
            claim["recipient_hashes"] = sorted(configured)
            claim["delivered_recipient_hashes"] = sorted(delivered)
            claim["failed_recipient_hashes"] = sorted(set(str(item) for item in failed_recipient_hashes if str(item)))
            claim["status"] = "uncertain" if uncertain else "delivered" if not pending else "retryable"
            if claim["status"] == "delivered":
                claim["delivered_at"] = current.isoformat()
            claim["updated_at"] = current.isoformat()
            claim["lease_until"] = None
            claims[key] = claim
            self._write_payload_locked({**payload, "schema_version": 1, "events": records, "delivery_claims": claims})
            self.delivery_claims = claims
            self.records = records
            return dict(claim)
